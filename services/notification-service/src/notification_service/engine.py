"""The monolith's `Notifier` engine (src/streamscope/notify.py:_alarm, _health, _gate, _route, _watch_inputs, _input_event, _expire,
_digest, _flush), ported line by line over an explicit `State` object. No I/O, no threads: the clock is injected, the dispatcher persists the state
once per tick and sends the `Delivery` objects through the outbox.

Differences from the monolith (every one is deliberate; design sections 2, 4 and 5):
* the state lives in `State` (persisted by the dispatcher) instead of instance attributes;
* `_flush` produces `Delivery` rows (rendered body, item keys, idempotency key) instead of calling `_submit_send`; sending, retry and the log are the
  outbox's job;
* `_watch_inputs` measures signal freshness against the snapshot time (`snapshot_at`) when the feed has one, skips `frozen` sources (stale legacy
  feed) without dropping their state, and the 30 s start-up grace applies only to a cold start (no persisted detector state);
* the heartbeat is only flagged here (`heartbeat_due`); the leader performs the GET;
* instance falls back to `default_instance` (NT_DEFAULT_INSTANCE), not to `platform.node()` (the pod name).
* 2.3.0: the mutes come from the table `mutes` and the maintenance windows from a copy of report-service's (`muted`, `planned`);
Everything else, including every constant, string and ordering, is the original's.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from streamscope import channel_status, incident_messages

from . import tzclock as time          # `time.time` / `localtime` / `strftime`: the runtime timezone hook (tzclock.py)
from .notify_vendored import (DEFAULTS, HEALTH, INPUT_STATE_CODES, PRIORITY_SEVERITY, RANK, STARTUP_GRACE_S, STATEFUL_HEALTH, SECRET_FIELDS,
                              _alarm_texts, _content_items, _duration, _hush, _input_step, _meta_code, _short, _when, instance, render,
                              rule_wants)

QUEUE_MAX = 10000


@dataclass
class State:
    """Everything the engine needs to continue after a restart or a take-over (design 5). Persisted per tick by PgStore."""
    windows: dict[tuple[str, ...], dict[str, Any]] = field(default_factory=dict)
    active: set[tuple[str, ...]] = field(default_factory=set)
    pending: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    sent_times: dict[str, deque] = field(default_factory=dict)
    incident_sent: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)     # (destination, incident) -> memory
    inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    last_heartbeat: float = 0.0
    next_pid: int = 1
    dropped: int = 0                         # in-memory counter of this leader's queue overflows; the poison/over-age counters live in `meta`

    def new_pid(self) -> int:
        pid = self.next_pid
        self.next_pid += 1
        return pid

    def tables(self) -> dict[str, dict[tuple, tuple]]:
        """Row images per table, keyed by primary key (the store diffs two of these)."""
        out: dict[str, dict[tuple, tuple]] = {"inputs": {}, "names": {}, "windows": {}, "active": {}, "pending": {}, "sent_times": {}, "incident_sent": {}}
        for sid, s in self.inputs.items():
            out["inputs"][(sid,)] = (bool(s.get("down")), s.get("bad_since"), s.get("good_since"), s.get("down_since"))
        for sid, name in self.names.items():
            out["names"][(sid,)] = (name,)
        for full, w in self.windows.items():
            out["windows"][(full[0], tuple(full[1:]))] = (w["until"], w["count"], w["first"], w["last"], w["sample"])
        for full in self.active:
            out["active"][(full[0], tuple(full[1:]))] = ()
        for cid, items in self.pending.items():
            for item in items:
                out["pending"][(item["_pid"],)] = (cid, {k: v for k, v in item.items() if k != "_pid"}, item["queued"], item.get("key"))
        for cid, times in self.sent_times.items():
            for ts in times:
                out["sent_times"][(cid, ts)] = ()
        for key, memory in self.incident_sent.items():
            out["incident_sent"][key] = (memory,)
        return out

    @staticmethod
    def from_tables(rows: dict[str, list[tuple]]) -> "State":
        """Inverse of `tables`, from the raw database rows (column order as in store.LOAD_SQL)."""
        st = State()
        for sid, down, bad, good, since in rows.get("inputs", []):
            entry: dict[str, Any] = {"down": down, "bad_since": bad, "good_since": good}
            if since is not None:
                entry["down_since"] = since
            st.inputs[sid] = entry
        for sid, name in rows.get("names", []):
            st.names[sid] = name
        for rule_id, key, until, count, first, last, sample in rows.get("windows", []):
            st.windows[(rule_id, *key)] = {"until": until, "count": count, "first": first, "last": last, "sample": sample, "key": tuple(key)}
        for rule_id, key in rows.get("active", []):
            st.active.add((rule_id, *key))
        for pid, cid, item, queued, key in rows.get("pending", []):
            st.pending.setdefault(cid, []).append({**item, "queued": queued, "_pid": pid})
            st.next_pid = max(st.next_pid, pid + 1)
        for cid, ts in rows.get("sent_times", []):
            st.sent_times.setdefault(cid, deque()).append(ts)
        for destination, incident, memory in rows.get("incident_sent", []):
            st.incident_sent[(destination, incident)] = memory
        return st


@dataclass
class Delivery:
    """One rendered batch for one channel: the outbox row (design 5). `body` is `json.dumps(payload)` exactly as the monolith sends it."""
    channel_id: str
    channel_name: str
    body: str
    title: str
    subject: str
    count: int
    item_keys: list[str]
    snapshot: dict[str, Any]                 # render inputs without secrets: {"channel", "cfg", "items"} (gate G3 re-renders from it)
    created_at: float
    idem_key: str


def idem_key(channel_id: str, item_keys: list[str]) -> str:
    return hashlib.sha256((channel_id + "\n" + "\n".join(sorted(item_keys))).encode()).hexdigest()


class Engine:
    def __init__(self, state: State | None = None, *, streams: Callable[[], list[dict[str, Any]]] | None = None,
                 clock: Callable[[], float] = time.time, default_instance: str = "") -> None:
        self.state = state if state is not None else State()
        self.streams = streams or (lambda: [])
        self.clock = clock
        self.default_instance = default_instance
        self.settings: dict[str, Any] = json.loads(json.dumps(DEFAULTS))
        self.cfg: dict[str, Any] = self._effective(self.settings)
        self.muted: dict[str, float] = {}                # source id -> end of its mute (the dispatcher reads the table)
        self.planned: Callable[[str, float], dict[str, Any] | None] = lambda sid, now: None
        self.incident_selection: dict[str, Any] = incident_messages.EMPTY            # (the dispatcher reads the table)
        self.incident_source: incident_messages.Source | None = None
        self.incident_cover: dict[str, tuple[set[str] | None, set[str]]] = {}
        self.queue: deque[tuple[str, dict[str, Any]]] = deque()
        self.deliveries: list[Delivery] = []
        self.heartbeat_due = False
        self.started = clock()
        self.cold = not self.state.inputs                 # a take-over with detector state resumes without the start-up grace (design 4)
        self.last_watch = 0.0
        self.shutting_down = False
        self._seq = 0

    # -------------------------------------------------------------- settings
    def _effective(self, settings: dict[str, Any]) -> dict[str, Any]:
        return {**settings, "instance_name": settings.get("instance_name") or self.default_instance}

    def set_settings(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        self.cfg = self._effective(settings)

    def submit(self, kind: str, record: dict[str, Any]) -> None:
        """Never blocks or raises (the monolith's Store listener). Disabled settings drop the event, a full queue counts it."""
        if not self.settings.get("enabled"):
            return
        if len(self.queue) >= QUEUE_MAX:
            self.state.dropped += 1
            return
        self.queue.append((kind, record))

    def take_deliveries(self) -> list[Delivery]:
        out, self.deliveries = self.deliveries, []
        return out

    def _key(self, prefix: str, *parts: Any) -> str:
        self._seq += 1
        return ":".join([prefix, *(str(p) for p in parts), f"n{self._seq}"])

    # -------------------------------------------------------------- dispatcher
    def tick(self, now: float | None = None, flush_all: bool = False, healthy: bool = True) -> None:
        now = self.clock() if now is None else now
        cfg = self.cfg
        while self.queue:
            kind, record = self.queue.popleft()
            if cfg["enabled"]:
                (self._alarm if kind == "alarm" else self._health)(cfg, record, now)
        if not cfg["enabled"]:
            self.state.pending.clear()
            self.state.windows.clear()
            self.state.active.clear()
            self.state.inputs.clear()
            self.state.incident_sent.clear()
            self.incident_cover = {}
            return
        if now - self.last_watch >= 2 and not self.shutting_down:
            self.last_watch = now
            self._watch_inputs(cfg, now)
            self._watch_incidents(cfg, now)
        self._expire(cfg, now)
        self._flush(cfg, now, flush_all)
        if cfg["heartbeat_url"] and now - self.state.last_heartbeat >= cfg["heartbeat_interval_s"] and not self.shutting_down and healthy:
            self.state.last_heartbeat = now
            self.heartbeat_due = True

    def silent(self, sid: str, now: float) -> bool:
        """No message about this channel: muted, or inside a maintenance window (the monolith's `Notifier.silent`)."""
        return self.muted.get(sid, 0.0) > now or self.planned(sid, now) is not None

    def _watch_incidents(self, cfg: dict[str, Any], now: float) -> None:
        queued, self.state.incident_sent, self.incident_cover = incident_messages.notify_step(
            cfg, self.incident_selection, self.incident_source, self.state.incident_sent, now, self.silent, _when, instance(cfg))
        for cid, item in queued:
            self._route(cfg, item, {cid}, now)

    def _rules(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        return [r for r in cfg["rules"] if r["enabled"]]

    def _gate(self, rule: dict[str, Any], key: tuple[str, ...], item: dict[str, Any], now: float) -> bool:
        window = rule["repeat_window_s"]
        if not window:
            return True
        full = (rule["id"], *key)
        current = self.state.windows.get(full)
        if current and now < current["until"]:
            current["count"] += 1
            current["first"] = current["first"] or item["ts"]
            current["last"] = item["ts"]
            current["sample"] = item
            return False
        self.state.windows[full] = {"until": now + window, "count": 0, "first": None, "last": None, "sample": item, "key": key}
        return True

    def _route(self, cfg: dict[str, Any], item: dict[str, Any], targets: set[str], now: float) -> None:
        enabled = {c["id"] for c in cfg["channels"] if c["enabled"]}
        for cid in targets & enabled:
            self.state.pending.setdefault(cid, []).append({**item, "queued": now, "_pid": self.state.new_pid()})

    def _matches_input(self, rule: dict[str, Any], stream_id: str) -> bool:
        return not rule["inputs"] or stream_id in rule["inputs"]

    def _link(self, cfg: dict[str, Any], view: str) -> str:
        return f"{cfg['public_url']}/#{view}" if cfg["public_url"] else ""

    def _alarm(self, cfg: dict[str, Any], record: dict[str, Any], now: float) -> None:
        sid, code, priority = record["stream_id"], record["code"], int(record["priority"])
        if self.silent(sid, now) or str(code).upper() in channel_status.CONTENT_CODES:
            return  # content messages come from the channel state (_watch_inputs): one per fault, and one when it ends
        pid = record.get("pid")
        match = str(code).upper()  # case-insensitive: codes are stored upper case, older senders used "CC_error"
        meta = [_meta_code(code)]
        if pid is not None:
            meta.append(f"PID {pid} (0x{int(pid):04X})")
        meta += [_when(record["ts"]), instance(cfg)]
        item = {
            "severity": PRIORITY_SEVERITY.get(priority, "info"),
            "subject": self.state.names.get(sid, sid),
            **_alarm_texts(str(code), priority, record.get("message")),
            "meta": meta,
            "ts": record["ts"],
            "link": self._link(cfg, f"alarms/{sid}"),
            "code": code,
            "priority": priority,
            "key": record.get("key") or self._key("a", sid, code, repr(record["ts"])),
        }
        targets: set[str] = set()
        for rule in self._rules(cfg):
            if not rule["alarms"] or not self._matches_input(rule, sid):
                continue
            if not rule_wants(rule, match, priority):
                continue
            if rule["input_state"] and match in INPUT_STATE_CODES and match not in rule["codes"]:
                continue
            if self._gate(rule, ("alarm", sid, match), item, now):
                targets |= set(rule["channels"])
        self._route(cfg, item, targets, now)

    def _health(self, cfg: dict[str, Any], record: dict[str, Any], now: float) -> None:
        code = record["code"]
        recovered = code.endswith("_OK")
        base = code[:-3] if recovered else code
        label = HEALTH.get(base, base.replace("_", " ").capitalize())
        severity = "ok" if recovered else record["severity"] if record["severity"] in RANK else "info"
        item = {
            "severity": severity,
            "subject": instance(cfg),
            "title": f"{label} — recovered" if recovered else label,
            "text": _short(record.get("message")),
            "meta": [code, _when(record["ts"])],
            "ts": record["ts"],
            "link": self._link(cfg, "health"),
            "code": code,
            "key": record.get("key") or self._key("h", code, repr(record["ts"])),
        }
        targets: set[str] = set()
        for rule in self._rules(cfg):
            if not rule["health"]:
                continue
            key = (rule["id"], "health", base)
            if recovered:
                if rule["resolved"] and key in self.state.active:
                    self.state.active.discard(key)
                    targets |= set(rule["channels"])
                continue
            if RANK[severity] < RANK[rule["health_min_severity"]]:
                continue
            if self._gate(rule, ("health", base), item, now):
                targets |= set(rule["channels"])
                if base in STATEFUL_HEALTH:
                    self.state.active.add(key)
        self._route(cfg, item, targets, now)

    def _watch_inputs(self, cfg: dict[str, Any], now: float) -> None:
        try:
            streams = self.streams()
        except Exception:
            return
        inputs = self.state.inputs
        seen = set()
        for stream in streams:
            sid = stream["id"]
            self.state.names[sid] = stream.get("name") or sid
            if stream.get("frozen"):                      # stale legacy feed: no decision this tick, the state stays (design 4, deviation 2)
                seen.add(sid)
                continue
            if stream.get("status") == "disabled" or not stream.get("enabled", True):
                inputs.pop(sid, None)
                self.state.active.difference_update({key for key in self.state.active if key[1:3] == ("content", sid)})
                continue
            seen.add(sid)
            ref = stream.get("snapshot_at", now)           # deviation 1: freshness against the snapshot, not the service clock
            state = inputs.setdefault(sid, {"down": False, "bad_since": None, "good_since": now})
            silent = self.silent(sid, now)
            if silent:
                _hush(self.state.windows, self.state.active, state, sid)
            step = _input_step(state, stream, now, ref, cfg["input_down_after_s"],
                               not silent and (not self.cold or now - self.started >= STARTUP_GRACE_S))
            if step:
                self._input_event(cfg, sid, step[0], step[1], now, step[2])
            if not silent and (not self.cold or now - self.started >= STARTUP_GRACE_S) and not state["down"]:
                self._content_events(cfg, stream, sid, now)
        for sid in set(inputs) - seen:
            inputs.pop(sid)
            self.state.active.difference_update({key for key in self.state.active if key[1:3] == ("content", sid)})

    def _input_event(self, cfg: dict[str, Any], sid: str, down: bool, text: str, now: float, extra: dict[str, str]) -> None:
        state = self.state.inputs[sid]
        extra = dict(extra)
        cause = extra.pop("cause_code", "")
        item = {
            "severity": "critical" if down else "ok",
            "subject": self.state.names.get(sid, sid),
            "title": "Input down" if down else "Input restored",
            "text": text,
            "meta": [f"since {_when(state['down_since'])}" if down else f"down {_when(state['down_since'])} – {time.strftime('%H:%M:%S', time.localtime(now))}",
                     *([cause] if cause else []), instance(cfg)],
            **extra,
            "ts": now,
            "link": self._link(cfg, f"alarms/{sid}"),
            "code": "INPUT_DOWN" if down else "INPUT_RESTORED",
            "since": state["down_since"],
            "sid": sid,
            "key": f"i:{sid}:{'down' if down else 'up'}:{state['down_since']!r}",
        }
        targets: set[str] = set()
        for rule in self._rules(cfg):
            if not rule["input_state"] or not self._matches_input(rule, sid):
                continue
            key = (rule["id"], "input", sid)
            if down:
                if self._gate(rule, ("input", sid), item, now):
                    self.state.active.add(key)
                    targets |= set(rule["channels"])
            elif rule["resolved"] and key in self.state.active:
                self.state.active.discard(key)
                targets |= set(rule["channels"])
        self._route(cfg, item, targets, now)

    def _content_events(self, cfg: dict[str, Any], stream: dict[str, Any], sid: str, now: float) -> None:
        rules = [r for r in self._rules(cfg) if self._matches_input(r, sid)]
        for rule, code, fault, fields in _content_items(self.state.active, rules, stream, sid, now):
            item = {"subject": self.state.names.get(sid, sid), **fields,
                    "meta": [_meta_code(code), _when(fields.get("since", now)), instance(cfg)],
                    "ts": now, "link": self._link(cfg, f"alarms/{sid}"), "code": code,
                    "key": f"c:{sid}:{code}:{'on' if fault else 'off'}:{now!r}"}
            if fault:
                if not self._gate(rule, ("content", sid, code), item, now):
                    continue
                self.state.active.add((rule["id"], "content", sid, code, "sent"))
            self._route(cfg, item, set(rule["channels"]), now)

    def _expire(self, cfg: dict[str, Any], now: float) -> None:
        rules = {r["id"]: r for r in self._rules(cfg)}
        for full, window in list(self.state.windows.items()):
            if now < window["until"]:
                continue
            rule = rules.get(full[0])
            muted = full[1] in ("input", "alarm", "content") and self.silent(full[2], now)
            if muted or not rule or not window["count"]:
                self.state.windows.pop(full)
                continue
            if rule["repeat_digest"]:
                self._route(cfg, self._digest(cfg, rule, window), set(rule["channels"]), now)
            window.update(until=now + rule["repeat_window_s"], count=0, first=None, last=None)

    def _digest(self, cfg: dict[str, Any], rule: dict[str, Any], window: dict[str, Any]) -> dict[str, Any]:
        sample, count, span = window["sample"], window["count"], _duration(rule["repeat_window_s"])
        kind = window["key"][0]
        if kind == "input":
            sid = window["key"][1]
            down = self.state.inputs.get(sid, {}).get("down")
            title = f"Input unstable — {count} more outage{'s' if count > 1 else ''} in {span}"
            text = "Currently down" if down else "Currently receiving"
            first_meta = "INPUT_DOWN"
            sample = {k: v for k, v in sample.items() if down or k not in ("action", "tell", "detail")}
        else:
            label = sample["title"]
            title = f"{label} repeated {count}× in {span}"
            last = sample.get("detail") or sample["text"]
            text = f"Last: {last}" if last else ""
            first_meta = sample["meta"][0]
            sample = {k: v for k, v in sample.items() if k != "detail"}
        meta = [first_meta, f"{_when(window['first'])} – {time.strftime('%H:%M:%S', time.localtime(window['last']))}", instance(cfg)]
        ts = window["last"] or sample["ts"]
        key = f"d:{rule['id']}:{':'.join(window['key'])}:{window['until']!r}"
        return {**sample, "severity": "repeat", "title": title, "text": text, "meta": meta, "ts": ts, "since": ts - rule["repeat_window_s"], "key": key}

    def _flush(self, cfg: dict[str, Any], now: float, flush_all: bool) -> None:
        channels = {c["id"]: c for c in cfg["channels"] if c["enabled"]}
        for cid, items in list(self.state.pending.items()):
            if not items:
                continue
            channel = channels.get(cid)
            if not channel:
                self.state.pending.pop(cid)
                continue
            items, waiting = incident_messages.split(items, now, self.incident_cover.get(cid), flush_all)
            self.state.pending[cid] = items + waiting
            if not items:
                continue
            if not flush_all and now - items[0]["queued"] < cfg["group_window_s"]:
                continue
            times = self.state.sent_times.setdefault(cid, deque())
            interval = channel.get("min_interval_s", 0) if channel["type"] == "email" else 0
            while times and now - times[0] >= max(60, interval):
                times.popleft()
            if interval and times and now - times[-1] < interval and not flush_all:
                continue                                  # email pacing: everything meanwhile stays pending and goes out in the next mail
            if sum(1 for t in times if now - t < 60) >= cfg["max_per_minute"] and not flush_all:
                continue
            times.append(now)
            self.state.pending[cid] = waiting
            batch = [{k: v for k, v in i.items() if k != "_pid"} for i in items]
            view = {k: v for k, v in channel.items() if k not in (*SECRET_FIELDS, "hint", "configured")}
            _url, payload = render({**view, **{f: "" for f in SECRET_FIELDS}}, batch, cfg)   # secrets are added by the sender, never stored
            title = items[0]["title"] if len(items) == 1 else f"{len(items)} notifications"
            subject = items[0]["subject"] if len(items) == 1 else ""
            keys = [i["key"] for i in batch]
            self.deliveries.append(Delivery(
                channel_id=cid, channel_name=channel["name"], body=json.dumps(payload), title=title, subject=subject, count=len(items), item_keys=keys,
                snapshot={"channel": view, "cfg": {"public_url": cfg["public_url"], "instance_name": cfg["instance_name"]}, "items": copy.deepcopy(batch)},
                created_at=now, idem_key=idem_key(cid, keys)))
