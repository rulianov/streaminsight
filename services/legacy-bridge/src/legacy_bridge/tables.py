"""Table specs: the tailer is generic; a table is added by values plus a row-to-envelope mapping.
1.0.0 wired `alarms`; 1.1.0 (cycle 8) adds `scte35` (design docs/design/cycle8-scte35-service.md section 4); 1.3.0 (cycle 10) adds `events` (host health,
docs/design/cycle10-notification-service.md section 3). Still one table per process."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]           # SELECT list, in the order the envelope carries them
    key: str = "id"                    # INTEGER PRIMARY KEY (rowid)
    ts: str = "ts"
    raised_subject: str = ""
    sync_subject: str = ""
    schema_raised: str = ""
    schema_sync: str = ""
    msg_prefix: str = ""               # Nats-Msg-Id: <msg_prefix>/<id>/<repr(ts)>
    build_data: Callable[[tuple, float], dict[str, Any]] | None = None   # (row, bridged_at) -> envelope `data`
    bad_row: Callable[[tuple], bool] | None = None                       # row the mapping can only carry verbatim (counted)

    @property
    def select(self) -> str:
        return ", ".join(self.columns)


def _alarm_data(row: tuple, bridged_at: float) -> dict[str, Any]:
    rid, _ts, _stream, priority, code, message, pid, value, ack = row
    return {"origin": "legacy", "legacy_id": rid, "priority": priority, "code": code, "message": message,
            "pid": pid, "value": value, "acknowledged": ack, "shadow": False, "bridged_at": bridged_at}


def _scte35_event(text: Any) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _scte35_data(row: tuple, bridged_at: float) -> dict[str, Any]:
    rid, _ts, stream_id, command, event_id, pts_time, text = row
    event = _scte35_event(text)
    data = {"origin": "file" if str(stream_id).startswith("file:") else "live", "legacy_id": rid, "analysis_id": None, "path": None,
            "columns": {"command": command, "event_id": event_id, "pts_time": pts_time},
            "event": event, "shadow": False, "bridged_at": bridged_at}
    if event is None:
        data["data_text"] = text         # not JSON (never seen in practice): carried verbatim, stored as legacy did
    return data


def _health_data(row: tuple, bridged_at: float) -> dict[str, Any]:
    rid, _ts, source, severity, code, message = row
    return {"origin": "legacy", "legacy_id": rid, "severity": severity, "source": source, "code": code, "message": message, "bridged_at": bridged_at}


ALARMS = TableSpec(
    name="alarms",
    columns=("id", "ts", "stream_id", "priority", "code", "message", "pid", "value", "acknowledged"),
    raised_subject="si.v1.alarm.raised",
    sync_subject="si.v1.alarm.sync",
    schema_raised="si.alarm.raised",
    schema_sync="si.alarm.sync",
    msg_prefix="legacy-core/alarms",
    build_data=_alarm_data,
)

SCTE35 = TableSpec(
    name="scte35",
    columns=("id", "ts", "stream_id", "command", "event_id", "pts_time", "data"),
    raised_subject="si.v1.scte35.event",
    sync_subject="si.v1.scte35.sync",
    schema_raised="si.scte35.event",
    schema_sync="si.scte35.sync",
    msg_prefix="legacy-core/scte35",
    build_data=_scte35_data,
    bad_row=lambda row: _scte35_event(row[6]) is None,
)

# 1.3.0 (cycle 10): legacy `events` (id INTEGER PRIMARY KEY, ts, severity, source, code, message; store.py:80). No sync / anti-entropy: the consumer
# (notification-service) only needs the live tail, and nobody asks for a resync of this subject. The third column is the row's `source`, which becomes the
# envelope's source_id (every bridged table starts with id, ts, <source>).
EVENTS = TableSpec(
    name="events",
    columns=("id", "ts", "source", "severity", "code", "message"),
    raised_subject="si.v1.health.event",
    sync_subject="si.v1.health.sync",
    schema_raised="si.health.event",
    schema_sync="si.health.sync",
    msg_prefix="legacy-core/events",
    build_data=_health_data,
)

TABLES = {"alarms": ALARMS, "scte35": SCTE35, "events": EVENTS}


def spec_for(name: str) -> TableSpec:
    if name not in TABLES:
        raise ValueError(f"table {name!r} is not bridged in this release (supported: {', '.join(TABLES)})")
    return TABLES[name]
