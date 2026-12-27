"""Ad marker supervision (2.7.0, package 7B). See docs/design/incidents-contract.md.

The settings of a channel are `channel_settings.markers_of`; every check is off unless set. `step` is the rule for one channel and
`tick` runs it over all of them. The single application uses both over its SQLite database (`start`), scte35-service over PostgreSQL.

A marker is a splice_insert or time_signal with a good CRC: splice_null is only a heartbeat. The state of a channel is one JSON
document, so that a restart raises nothing twice:

    {markers, watched_since, last_marker_at, break, raised: {code: {since, text}}, base, down_s, tick, cursor, seen: {row id: ts}}
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Iterable, Mapping

from . import channel_settings, incidents
from .psi import SEGMENTATION_OUT, _segmentation_type_id, _segmentations, scte35_brief

LOG = logging.getLogger(__name__)
PATH = "/api/scte35/watch"
MISSING, NO_RETURN, BREAK_LONG = "SCTE35_MISSING", "SCTE35_NO_RETURN", "SCTE35_BREAK_LONG"
BREAK_CODES = (NO_RETURN, BREAK_LONG)
PRIORITY = 2
INTERVAL_S = 5.0
OVERLAP_S = 300.0       # events are read again this far back: a row may arrive after a newer one
GAP_S = 3600.0          # not watched for longer than this: an open break and the quiet time start again
STALE_BREAK_S = 3600.0  # a break without announced length gives way to a new one after this
MAX_PREROLL_S = 60.0
MAX_EVENTS = 10000
COMMANDS = ("splice_insert", "time_signal")
# segmentation types that open or close a break (start, end = start + 1): advertisements and placement opportunities
BREAK_TYPES = frozenset({0x22, 0x23, *range(0x30, 0x3C), 0x44, 0x45, 0x46, 0x47})


def texts(markers: Mapping[str, Any]) -> dict[str, str]:
    return {MISSING: f"No advertisement marker for {markers.get('no_marker_h')} h",
            NO_RETURN: f"The advertisement break has not returned after {markers.get('no_return_s')} s",
            BREAK_LONG: f"The advertisement break runs {markers.get('overrun_s')} s longer than announced"}


def _new(markers: Mapping[str, Any], now: float) -> dict[str, Any]:
    return {"markers": dict(markers), "watched_since": now, "last_marker_at": None, "break": None, "raised": {},
            "base": now, "down_s": 0.0, "tick": now, "cursor": now, "seen": {}}


def since_of(state: Mapping[str, Any]) -> float:
    """Where the next read of stored events starts."""
    return max(state["watched_since"], state["cursor"] - OVERLAP_S)


def _raise(state: dict[str, Any], out: list, code: str, at: float, occurrence: float) -> None:
    if code in state["raised"]:
        return
    text = texts(state["markers"])[code]
    state["raised"][code] = {"since": at, "text": text}
    out.append({"code": code, "text": text, "at": at, "occurrence": occurrence})


def _close(state: dict[str, Any]) -> None:
    state["break"] = None
    for code in BREAK_CODES:
        state["raised"].pop(code, None)


def _due(state: dict[str, Any], at: float, out: list) -> None:
    """The alarms of the open break at time `at`; a break with auto_return ends by itself."""
    brk, markers = state["break"], state["markers"]
    if not brk:
        return
    start, length = brk["since"], brk["announced_s"]
    end = start + length if brk["auto_return"] and length else None
    limit = markers.get("no_return_s")
    if limit and at - start >= limit and (end is None or start + limit < end):
        _raise(state, out, NO_RETURN, start + limit, start)
    over = markers.get("overrun_s")
    if over and end is None and length is not None and at - start >= length + over:
        _raise(state, out, BREAK_LONG, start + length + over, start)
    if end is not None and at >= end:
        _close(state)


def _break_row(event: dict[str, Any]) -> dict[str, Any]:
    """`scte35_brief` of a marker as far as breaks go: `out` is None when it neither opens nor closes one. splice_insert says it
    itself; else the first advertisement or placement segmentation does (not a program, chapter or network one)."""
    row = scte35_brief({"data": event})
    if row.get("out_source") == "splice_insert" and event.get("command") == "splice_insert":
        return row
    for descriptor in _segmentations(event):
        kind = _segmentation_type_id(descriptor)
        if kind in BREAK_TYPES:
            length = descriptor.get("segmentation_duration_s")
            return {**row, "out": kind in SEGMENTATION_OUT, "event_id": descriptor.get("segmentation_event_id"),
                    "duration_s": length, "auto_return": False}
    return {**row, "out": None}


def _apply(state: dict[str, Any], ts: float, row: Mapping[str, Any]) -> None:
    state["last_marker_at"] = max(ts, state["last_marker_at"] or ts)
    state["down_s"] = 0.0
    state["raised"].pop(MISSING, None)
    outward = row.get("out")
    if outward is None:
        return
    if not outward:
        _close(state)
        return
    preroll, length, event_id = row.get("preroll_s"), row.get("duration_s"), row.get("event_id")
    start = ts + preroll if isinstance(preroll, (int, float)) and 0 < preroll <= MAX_PREROLL_S else ts
    brk = state["break"]
    if brk and event_id != brk["event_id"]:
        # another start while one is open is a part of it (nested segments), unless that one is overdue: then its return was lost
        if any(c in state["raised"] for c in BREAK_CODES) or ts >= brk["since"] + (brk["announced_s"] or STALE_BREAK_S):
            _close(state)
            brk = None
    if brk is None:
        state["break"] = {"since": start, "announced_s": length, "event_id": event_id, "auto_return": bool(row.get("auto_return"))}
    elif event_id == brk["event_id"] and brk["announced_s"] is None and length is not None:
        brk.update(announced_s=length, auto_return=bool(row.get("auto_return")))


def step(state: Mapping[str, Any] | None, markers: Mapping[str, Any], events: Iterable[Mapping[str, Any]], now: float,
         down: bool | None = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One look at one channel: -> (the new state, the alarms to raise now, each {code, text, at, occurrence}).

    `events` are stored SCTE-35 rows {id, ts, data} read from `since_of(state)`. `down`: True while the channel is down, None while
    it has no current data; neither counts as time without a marker."""
    out: list[dict[str, Any]] = []
    if state is None:
        return _new(markers, now), out
    state = json.loads(json.dumps(state))
    elapsed = max(0.0, now - state["tick"])
    state["tick"] = now
    if elapsed > GAP_S:             # the monitor did not run: what happened meanwhile is unknown
        _close(state)
        state.update(base=now, down_s=0.0, cursor=now, seen={}, last_marker_at=None)
        elapsed = 0.0
    old, state["markers"] = state["markers"], dict(markers)
    if markers.get("no_marker_h") and not old.get("no_marker_h"):
        state.update(base=now, down_s=0.0)
    for key, code in (("no_marker_h", MISSING), ("no_return_s", NO_RETURN), ("overrun_s", BREAK_LONG)):
        if not markers.get(key):
            state["raised"].pop(code, None)
    floor = since_of(state)
    for event in sorted(events, key=lambda e: (e["ts"], e["id"])):
        ts, key = event["ts"], str(event["id"])
        data = event.get("data")
        if key in state["seen"] or ts < floor or not isinstance(data, dict) or data.get("command") not in COMMANDS \
                or data.get("crc_ok") is False:
            continue
        state["seen"][key] = ts
        state["cursor"] = max(state["cursor"], min(ts, now))
        if down is False:
            _due(state, ts, out)    # what was overdue before this marker arrived
        _apply(state, ts, _break_row(data))
    horizon = since_of(state)
    state["seen"] = {k: t for k, t in state["seen"].items() if t >= horizon}
    if down is not False:
        state["down_s"] += elapsed
        if down:                    # the return may be lost with the signal
            _close(state)
        return state, out
    _due(state, now, out)
    hours = markers.get("no_marker_h")
    if hours:
        base = max(state["base"], state["last_marker_at"] or state["base"])
        if now - base - state["down_s"] >= hours * 3600:
            _raise(state, out, MISSING, now, base)
    return state, out


def tick(store: Any, markers: Mapping[str, Any], channels: Mapping[str, Mapping[str, Any]], now: float) -> None:
    """One look at all channels. `markers`: {id: markers_of}; `channels`: {id: an item of incidents.channels_from_status}.

    `store` has load() -> {id: state}, events(id, since) -> rows, commit(id, state, alarms) and delete(id)."""
    states = store.load()
    for sid in states:
        if sid not in markers or (channels.get(sid) or {}).get("gone"):
            store.delete(sid)
    for sid, doc in markers.items():
        channel = channels.get(sid)
        if channel is None or channel.get("gone"):
            continue
        try:
            state = states.get(sid)
            events = store.events(sid, since_of(state)) if state else []
            down = None if channel.get("state") == incidents.NOT_MONITORED else channel.get("state") == "down"
            new, alarms = step(state, doc, events, now, down)
            store.commit(sid, new, alarms)
        except Exception:
            LOG.exception("ad marker supervision failed for input %s", sid)


def view(states: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The body of GET /api/scte35/watch."""
    channels = []
    for sid in sorted(states):
        state = states[sid]
        brk = state["break"]
        channels.append({
            "stream_id": sid, "markers": state["markers"], "watched_since": state["watched_since"],
            "last_marker_at": state["last_marker_at"],
            "break": {key: brk[key] for key in ("since", "announced_s", "event_id")} if brk else None,
            "alarms": [{"code": code, "since": a["since"], "text": a["text"]} for code, a in sorted(state["raised"].items())]})
    return {"v": 1, "channels": channels}


class SqliteWatch:
    """The single application: state in its own table of the application database, events and alarms in the usual ones."""

    def __init__(self, manager: Any) -> None:
        self.manager, self.store = manager, manager.store

    def _table(self) -> None:
        self.store.db.execute("CREATE TABLE IF NOT EXISTS scte35_watch (stream_id TEXT PRIMARY KEY, data TEXT NOT NULL)")

    def load(self) -> dict[str, dict[str, Any]]:
        with self.store.lock, self.store.db:
            self._table()
            return {row[0]: json.loads(row[1]) for row in self.store.db.execute("SELECT stream_id,data FROM scte35_watch")}

    def events(self, stream_id: str, since: float) -> list[dict[str, Any]]:
        return self.store.scte35_list({"stream_id": stream_id, "since": since, "until": 1e12}, MAX_EVENTS)

    def commit(self, stream_id: str, state: dict[str, Any], alarms: list[dict[str, Any]]) -> None:
        # the state first: a stop in between loses an alarm rather than raising it twice
        with self.store.lock, self.store.db:
            self._table()
            self.store.db.execute("INSERT OR REPLACE INTO scte35_watch(stream_id,data) VALUES(?,?)", (stream_id, json.dumps(state)))
        for alarm in alarms:
            self.store.alarm(stream_id, PRIORITY, alarm["code"], alarm["text"], timestamp=alarm["at"])

    def delete(self, stream_id: str) -> None:
        with self.store.lock, self.store.db:
            self._table()
            self.store.db.execute("DELETE FROM scte35_watch WHERE stream_id=?", (stream_id,))

    def run_once(self, now: float | None = None) -> None:
        documents = channel_settings.SqliteSettings(self.manager).all()
        markers = channel_settings.markers_view(documents)["markers"]
        channels = {}
        if markers:
            channels = {c["id"]: c for c in incidents.channels_from_status(self.manager.status(lite=True)["streams"])}
        tick(self, markers, channels, time.time() if now is None else now)


def start(manager: Any) -> None:
    """Start the supervision in the single application; app.py calls this once (package 7A adds the call)."""
    if manager is None:
        return
    watch = SqliteWatch(manager)

    def run() -> None:
        while True:
            time.sleep(INTERVAL_S)
            try:
                watch.run_once()
            except Exception:
                LOG.exception("ad marker supervision failed")

    threading.Thread(target=run, name="scte35-watch", daemon=True).start()


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if method != "GET" or path != PATH:
        return False
    handler._json(view(SqliteWatch(handler.manager).load()))
    return True
