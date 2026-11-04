"""Event envelopes (plan 4.4, design 2.4). Pure functions; schemas in api/events/."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from .tables import TableSpec


@dataclass(frozen=True)
class Message:
    subject: str
    msg_id: str
    payload: bytes


def raised_msg_id(spec: TableSpec, row_id: int, ts: float) -> str:
    return f"{spec.msg_prefix}/{row_id}/{ts!r}"


def event_uuid(spec: TableSpec, row_id: int, ts: float) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, raised_msg_id(spec, row_id, ts)))


def dumps(obj: Any) -> bytes:
    # repr() round-trips floats exactly through json.dumps, so ts and value reach PostgreSQL bit for bit.
    return json.dumps(obj, separators=(",", ":")).encode()


def raised(spec: TableSpec, row: tuple, producer: str, bridged_at: float) -> Message:
    rid, ts, stream_id, priority, code, message, pid, value, ack = row
    env = {
        "schema": spec.schema_raised, "v": 1, "id": event_uuid(spec, rid, ts), "ts": ts, "source_id": stream_id,
        "producer": producer,
        "data": {"origin": "legacy", "legacy_id": rid, "priority": priority, "code": code, "message": message,
                 "pid": pid, "value": value, "acknowledged": ack, "shadow": False, "bridged_at": bridged_at},
    }
    return Message(spec.raised_subject, raised_msg_id(spec, rid, ts), dumps(env))


def sync(spec: TableSpec, rows: list[tuple], *, request_id: str, window_start_ts: float, floor_ts: float, upto_id: int,
         from_id: int, to_id: int, producer: str, now: float) -> Message:
    env = {
        "schema": spec.schema_sync, "v": 1, "id": str(uuid.uuid4()), "ts": now, "source_id": "legacy-core", "producer": producer,
        "data": {"origin": "legacy", "request_id": request_id, "window_start_ts": window_start_ts, "floor_ts": floor_ts,
                 "upto_id": upto_id, "from_id": from_id, "to_id": to_id, "rows": [list(r) for r in rows]},
    }
    return Message(spec.sync_subject, f"{spec.msg_prefix}/sync/{request_id}/{from_id}", dumps(env))
