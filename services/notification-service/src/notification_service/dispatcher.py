"""The leader's loop (design 2 and 5): drain the two ordered consumers -> engine -> input watch -> expire -> flush -> ONE PostgreSQL transaction
(epoch check, state diff, cursors, dedupe keys, outbox rows) -> hand the new deliveries to the senders.

Processing is effectively-once: the cursor, the engine state and the outbox rows of a batch commit together or not at all. Anything that fails
after the engine has run (database down, fenced) drops the in-memory engine; the next step reloads the state from PostgreSQL and resubscribes
from the stored cursor (so "rollback leaves memory untouched" cannot happen).
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

import psycopg
from streamscope import incident_messages

from . import delivery as dv
from .config import Config
from .engine import Engine, State
from .feeds import Feeds
from .log import log
from .metrics import Metrics
from .nats_source import Delivered, Source
from .secrets import SecretCache
from .sender import Sender
from . import timezone as tz
from .store import FencedError, PgStore

PRUNE_EVERY_S = 600.0
STATUS_EVERY_S = 5.0
SETTINGS_EVERY_S = 1.0


class BadEvent(ValueError):
    pass


def decode_alarm(d: Delivered) -> tuple[dict[str, Any], str]:
    """si.v1.alarm.recorded envelope -> (monolith alarm record, dedupe key = the envelope id, a uuid5 of the Nats-Msg-Id)."""
    try:
        env = json.loads(d.data)
    except ValueError as exc:
        raise BadEvent(f"bad JSON: {exc}") from exc
    if not isinstance(env, dict) or env.get("v") != 1 or env.get("schema") != "si.alarm.recorded" or not isinstance(env.get("data"), dict):
        raise BadEvent("not a si.alarm.recorded v1 envelope")
    data, ts = env["data"], env.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        raise BadEvent("ts must be a number")
    sid = env.get("source_id")
    if not isinstance(sid, str) or not isinstance(data.get("code"), str) or type(data.get("priority")) is not int or type(data.get("alarm_id")) is not int:
        raise BadEvent("source_id, code, priority and alarm_id are required")
    pid = data.get("pid")
    if pid is not None and type(pid) is not int:
        raise BadEvent("pid must be an integer or null")
    eid = str(env.get("id") or "")
    record = {"ts": ts, "stream_id": sid, "priority": data["priority"], "code": data["code"], "message": str(data.get("message") or ""),
              "pid": pid, "value": data.get("value"), "key": f"a:{data['alarm_id']}:{ts!r}"}
    return record, f"alarm:{eid or record['key']}"


def decode_health(d: Delivered) -> tuple[dict[str, Any], str]:
    """si.v1.health.event envelope -> (monolith event record {ts, severity, source, code, message}, dedupe key)."""
    try:
        env = json.loads(d.data)
    except ValueError as exc:
        raise BadEvent(f"bad JSON: {exc}") from exc
    if not isinstance(env, dict) or env.get("v") != 1 or env.get("schema") != "si.health.event" or not isinstance(env.get("data"), dict):
        raise BadEvent("not a si.health.event v1 envelope")
    data, ts = env["data"], env.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not isinstance(data.get("code"), str) or not isinstance(data.get("severity"), str):
        raise BadEvent("ts, code and severity are required")
    eid = str(env.get("id") or f"{data['code']}:{ts!r}")
    return ({"ts": ts, "severity": data["severity"], "source": str(data.get("source") or ""), "code": data["code"],
             "message": str(data.get("message") or ""), "key": f"h:{eid}"}, f"health:{eid}")


DECODERS = {"alarm": decode_alarm, "health": decode_health}


class Dispatcher:
    def __init__(self, cfg: Config, store: PgStore, sources: dict[str, Source], feeds: Feeds, secrets: SecretCache, metrics: Metrics,
                 clock: Callable[[], float] = time.time, sender_factory: Callable[[int], Sender] | None = None,
                 heartbeat: Callable[[str], None] | None = None,
                 planned: Callable[[str, float], dict[str, Any] | None] | None = None,
                 incidents: incident_messages.Source | None = None) -> None:
        self.cfg, self.store, self.sources, self.feeds, self.secrets, self.metrics, self.clock = cfg, store, sources, feeds, secrets, metrics, clock
        self.sender_factory = sender_factory or (lambda epoch: Sender(cfg, store, secrets, epoch, metrics, clock=clock))
        self.heartbeat_fn = heartbeat
        self.planned = planned
        self.incidents = incidents
        self.epoch = 0
        self.engine: Engine | None = None
        self.persisted: dict[str, dict[tuple, tuple]] = {}
        self.cursors: dict[str, int] = {}
        self.subscribed: set[str] = set()
        self.sender: Sender | None = None
        self.settings_stamp: tuple[str, str | None] | None = None
        self.last_settings_poll = 0.0
        self.last_status = 0.0
        self.last_prune = 0.0
        self.last_tick = clock()
        self.stop_event = threading.Event()
        self.lag: dict[str, int] = {"alarm": 0, "health": 0}
        self.backoff = 0.0
        self.finished = threading.Event()
        self.tz_mode: str | None = None
        self.all_failing = False

    # ------------------------------------------------------------------ take-over
    def takeover(self) -> int:
        self.epoch = self.store.become_leader(self.cfg.identity)
        self.engine = None
        self.sender = self.sender_factory(self.epoch)
        n = self.store.indoubt(self.epoch, self.cfg.indoubt_policy, self.clock())
        if n:
            self.metrics.inc("notify_indoubt_total", n)
            log("takeover.indoubt", level="warning", count=n, policy=self.cfg.indoubt_policy)
        self.metrics.set("notify_leader_epoch", self.epoch)
        self.metrics.inc("notify_leader_transitions_total")
        log("takeover", epoch=self.epoch)
        self._load()
        return self.epoch

    def _load(self) -> None:
        state = self.store.load_state()
        engine = Engine(state, streams=self.feeds.streams, clock=self.clock, default_instance=self.cfg.default_instance)
        row = self.store.get_settings()
        engine.set_settings(row["cfg"])
        if self.planned:
            engine.planned = self.planned
        engine.incident_source = self.incidents
        engine.incident_selection = self.store.get_incident_settings()
        self._poll_mutes(engine)
        self.settings_stamp = (row["revision"], row["secret_rv"])
        self.secrets.sync(row["secret_rv"])
        self.engine = engine
        self.persisted = state.tables()
        self.cursors = self.store.cursors()
        for src in self.sources.values():
            self._unsubscribe(src)
        self.subscribed.clear()

    def _unsubscribe(self, src: Source) -> None:
        try:
            src.stop()
        except Exception:                                          # noqa: BLE001
            pass

    def _subscribe(self, name: str) -> None:
        src = self.sources[name]
        info = src.stream_info()
        last = self.cursors.get(name, 0)
        if last > info.last_seq:                                   # the stream was recreated: our cursor is ahead of it
            log("ingest.stream_reset", level="warning", consumer=name, last_seq=last, stream_last_seq=info.last_seq)
            last = max(info.first_seq - 1, 0)
            self.store.set_cursor(name, last)
            self.cursors[name] = last
        if info.first_seq > last + 1 and last > 0:
            log("ingest.gap", level="warning", consumer=name, expected=last + 1, first=info.first_seq)
            self.metrics.inc("notify_ingest_gaps_total", consumer=name)
        src.start(last + 1)
        self.subscribed.add(name)
        log("ingest.subscribed", consumer=name, from_seq=last + 1)

    def reset(self) -> None:
        """Drop the in-memory engine; the next step reloads everything from PostgreSQL (after a failed commit or a DB outage)."""
        self.engine = None
        for src in self.sources.values():
            self._unsubscribe(src)
        self.subscribed.clear()

    # ------------------------------------------------------------------ one tick
    def step(self) -> int:
        """One dispatcher iteration. Returns the number of messages drained. Raises FencedError (stop acting) or lets database errors through."""
        started = time.monotonic()
        if self.engine is None:
            self._load()
        engine = self.engine
        assert engine is not None
        now = self.clock()
        self._poll_settings(engine, now)
        batches: dict[str, list[Delivered]] = {}
        for name in self.sources:
            if name not in self.subscribed:
                try:
                    self._subscribe(name)
                except Exception as exc:                           # noqa: BLE001  (NATS down: try again next step; the input watch is frozen meanwhile)
                    self.metrics.inc("notify_ingest_errors_total", consumer=name)
                    log("ingest.subscribe_failed", level="warning", consumer=name, error=f"{type(exc).__name__}: {str(exc)[:150]}")
                    continue
            try:
                batches[name] = self.sources[name].get_batch(self.cfg.batch_max, 0.0)
            except Exception as exc:                               # noqa: BLE001
                self.subscribed.discard(name)
                log("ingest.read_failed", level="warning", consumer=name, error=type(exc).__name__)
        drained = sum(len(b) for b in batches.values())
        if drained:
            self._poll_settings(engine, now, force=True)
        nats_ok = all(s.connected for s in self.sources.values()) if self.sources else True
        healthy = (nats_ok and self.feeds.kv_synced and not self.all_failing) if self.cfg.heartbeat_requires_healthy else True      # Q3: ping only while the pipeline is healthy
        try:
            new_ids = self._commit(engine, batches, now, healthy)
        except FencedError:
            raise
        except BaseException:
            self.reset()
            raise
        self.last_tick = self.clock()
        self.backoff = 0.0
        if new_ids and self.sender:
            self.sender.ensure_workers()
        if engine.heartbeat_due:
            engine.heartbeat_due = False
            if self.heartbeat_fn:
                self.heartbeat_fn(engine.cfg["heartbeat_url"])
        self.metrics.observe("notify_tick_seconds", time.monotonic() - started)
        self._housekeeping(now)
        return drained

    def _poll_mutes(self, engine: Engine) -> None:
        engine.muted = {m["stream_id"]: m["end"] for m in self.store.list_mutes(self.clock())}

    def _poll_settings(self, engine: Engine, now: float, force: bool = False) -> None:
        """Once a second, and always before a non-empty batch is processed (events that arrive right after a save must see the new rules)."""
        if not force and now - self.last_settings_poll < SETTINGS_EVERY_S:
            return
        self.last_settings_poll = now
        self._poll_mutes(engine)
        engine.incident_selection = self.store.get_incident_settings()
        mode = self.store.get_runtime(tz.KEY, tz.DEFAULT_MODE)       # the timezone follows the persisted setting from the next alert on
        if mode != self.tz_mode:
            try:
                tz.apply(mode, self.cfg.server_timezone)
            except Exception:                                      # noqa: BLE001
                mode = tz.DEFAULT_MODE
                tz.apply(mode, self.cfg.server_timezone)
            self.tz_mode = mode
            log("timezone.changed", mode=mode)
        stamp = self.store.settings_stamp()
        if stamp != self.settings_stamp:
            row = self.store.get_settings()
            engine.set_settings(row["cfg"])
            self.settings_stamp = (row["revision"], row["secret_rv"])
            self.secrets.sync(row["secret_rv"])
            log("settings.reloaded", revision=row["revision"])

    def _commit(self, engine: Engine, batches: dict[str, list[Delivered]], now: float, healthy: bool) -> list[int]:
        with self.store.tick(self.epoch) as t:
            last_seq: dict[str, int] = {}
            dead: list[tuple[str, Delivered, str]] = []
            decoded: list[tuple[str, Delivered, dict[str, Any], str]] = []
            for name, batch in batches.items():
                for d in batch:
                    if d.seq <= self.cursors.get(name, 0):          # redelivery after a resubscribe: already processed
                        continue
                    last_seq[name] = max(last_seq.get(name, 0), d.seq)
                    try:
                        record, key = DECODERS[name](d)
                    except BadEvent as exc:
                        dead.append((name, d, str(exc)))
                        continue
                    decoded.append((name, d, record, key))
            seen = t.seen_among([k for _, _, _, k in decoded])
            fresh_keys: list[str] = []
            outcomes: dict[tuple[str, str], int] = {}

            def count(kind: str, outcome: str) -> None:
                outcomes[(kind, outcome)] = outcomes.get((kind, outcome), 0) + 1
            stale = 0
            for name, d, record, key in decoded:
                if key in seen or key in fresh_keys:
                    count(name, "dup")
                    continue
                fresh_keys.append(key)
                if name == "alarm" and now - record["ts"] > self.cfg.max_alarm_age_s:
                    stale += 1
                    count(name, "stale")
                    continue
                if not engine.settings.get("enabled"):
                    count(name, "disabled")
                    continue
                engine.submit("alarm" if name == "alarm" else "event", record)
                count(name, "matched")
            engine.tick(now, healthy=healthy)
            deliveries = engine.take_deliveries()
            for name, d, why in dead:
                t.dead_letter(name, d.seq, d.subject, why, d.data)
            t.bump("dropped", len(dead) + stale + engine.state.dropped)
            engine.state.dropped = 0
            for name, seq in last_seq.items():
                t.set_cursor(name, seq)
            t.add_seen(fresh_keys)
            if engine.state.last_heartbeat:
                t.heartbeat_mark(engine.state.last_heartbeat)
            tables = engine.state.tables()
            t.write_state(self.persisted, tables)
            ids = t.insert_deliveries(deliveries)
        # committed: only now remember what is persisted and which cursors moved
        self.persisted = tables
        for name, seq in last_seq.items():
            self.cursors[name] = max(self.cursors.get(name, 0), seq)
        for (kind, outcome), n in outcomes.items():
            self.metrics.inc("notify_events_total", n, kind=kind, outcome=outcome)
        if dead:
            self.metrics.inc("notify_events_total", len(dead), kind="any", outcome="poison")
            log("ingest.poison", level="warning", count=len(dead), first=dead[0][2][:100])
        return ids

    # ------------------------------------------------------------------ housekeeping
    def _housekeeping(self, now: float) -> None:
        engine = self.engine
        assert engine is not None
        state = engine.state
        self.metrics.set("notify_leader", 1)
        self.metrics.set("notify_inputs_down", sum(1 for s in state.inputs.values() if s.get("down")))
        for cid, items in state.pending.items():
            self.metrics.set("notify_pending_items", len(items), channel=cid)
        if now - self.last_status >= STATUS_EVERY_S:
            self.last_status = now
            self._publish_status(now)
        if now - self.last_prune >= PRUNE_EVERY_S:
            self.last_prune = now
            pruned = self.store.prune(now)
            if any(pruned.values()):
                log("pruned", **pruned)

    def _publish_status(self, now: float) -> None:
        lag: dict[str, int] = {}
        for name, src in self.sources.items():
            try:
                lag[name] = src.pending() if name in self.subscribed else -1
            except Exception:                                      # noqa: BLE001
                lag[name] = -1
            self.metrics.set("notify_ingest_lag_messages", max(lag[name], 0), consumer=name)
        self.lag = lag
        summary = dv.refresh_metrics(self.store, self.engine.settings if self.engine else {}, self.metrics, now)
        self.all_failing = summary["state"] == "failing"          # Q3: no heartbeat while nothing can be delivered anywhere
        counts = self.store.outbox_counts()
        for state, n in counts.items():
            self.metrics.set("notify_outbox", n, state=state)
        self.store.put_status({
            "leader": self.cfg.identity, "epoch": self.epoch, "lag": lag, "outbox": counts,
            "feeds": {"legacy_age_s": self.feeds.legacy_age(), **self.feeds.last_streams},
            "nats": all(s.connected for s in self.sources.values()) if self.sources else None, "delivery_state": summary["state"]}, now)

    # ------------------------------------------------------------------ loop
    fenced = False

    def run(self) -> None:
        """Leader loop until `stop_event`. FencedError ends it (the caller exits the process); other errors back off and reload."""
        try:
            while not self.stop_event.is_set():
                began = time.monotonic()
                try:
                    drained = self.step()
                    if drained >= self.cfg.batch_max:                  # catching up: no pause
                        continue
                except FencedError as exc:
                    log("fenced", level="error", error=str(exc))
                    self.fenced = True
                    return
                except (psycopg.Error, OSError) as exc:
                    self.backoff = min(30.0, max(1.0, self.backoff * 2))
                    log("dispatcher.db_error", level="error", error=str(exc).strip()[:200], backoff_s=self.backoff)
                    self.metrics.inc("notify_db_errors_total")
                    self.stop_event.wait(self.backoff)
                    continue
                except Exception as exc:                               # noqa: BLE001
                    self.backoff = min(30.0, max(1.0, self.backoff * 2))
                    log("dispatcher.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}", backoff_s=self.backoff)
                    self.stop_event.wait(self.backoff)
                    continue
                self.stop_event.wait(max(0.0, self.cfg.tick_s - (time.monotonic() - began)))
        finally:
            self._wind_down()
            self.finished.set()

    def _wind_down(self) -> None:
        """On this thread, after the loop ended: stop consuming, one last commit (state and cursors; NO flush_all, the next leader sends the pending
        items under the normal rate limits), then let the in-flight sends finish. The caller releases the Lease afterwards."""
        for src in self.sources.values():
            self._unsubscribe(src)
        if self.engine is not None and not self.fenced:
            try:
                self.engine.shutting_down = True
                self._commit(self.engine, {}, self.clock(), False)
            except Exception as exc:                                   # noqa: BLE001
                log("drain.commit_failed", level="warning", error=type(exc).__name__)
        if self.sender is not None:
            ended = self.sender.stop(self.cfg.drain_s)
            log("drain.senders", ended=ended)

    def drain(self, timeout: float) -> bool:
        """SIGTERM path (any thread): ask the loop to finish and wait for the wind-down. True when it completed in time."""
        self.stop_event.set()
        return self.finished.wait(timeout)
