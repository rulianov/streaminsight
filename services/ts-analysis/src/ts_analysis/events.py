"""Event envelopes for the outbox (plan 4.4). Pure functions: no I/O.

Subjects: si.v1.scte35.event (one message per result["scte35"][i]) and si.v1.analysis.done (one per analysis).
The JetStream header Nats-Msg-Id (= msg_id below) deduplicates inside the stream's 2 minute window; consumers
deduplicate on the envelope `id` (uuid5 of the same text).
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

SUBJECT_SCTE35 = "si.v1.scte35.event"
SUBJECT_DONE = "si.v1.analysis.done"

Event = tuple[str, str, str]          # (subject, msg_id, payload)


def source_id(path: str) -> str:
    """Exactly the legacy stream_id of a file analysis (monitor.py: f"file:{file_path.name}")."""
    return f"file:{Path(path).name}"


def _envelope(schema: str, key: str, ts: float, path: str, producer: str, data: dict[str, Any]) -> Event:
    envelope = {"schema": schema, "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)), "ts": ts,
                "source_id": source_id(path), "producer": producer, "data": data}
    subject = SUBJECT_SCTE35 if schema == "si.scte35.event" else SUBJECT_DONE
    return subject, key, json.dumps(envelope, separators=(",", ":"), default=str)


def done_event(analysis_id: int, path: str, status: str, error: str | None, scte35_count: int,
               producer: str, finished: float | None = None) -> Event:
    return _envelope("si.analysis.done", f"ts-analysis/{analysis_id}/done", finished if finished is not None else time.time(),
                     path, producer,
                     {"analysis_id": analysis_id, "path": path, "status": status, "error": error,
                      "scte35_count": scte35_count})


def scte35_key(analysis_id: int, index: int, created_ms: int | None = None) -> str:
    """Event key = Nats-Msg-Id = seed of the envelope uuid. With `created_ms` (the creation time of the analyses row, stable across
    retries and reaper re-queues) it is unique even if an analysis id is ever reused (cycle 8 finding F1). Without it: the 1.1.0 key,
    which stays what the rows already stored were keyed with."""
    ident = f"{analysis_id}" if created_ms is None else f"{analysis_id}.{int(created_ms)}"
    return f"ts-analysis/{ident}/scte35/{index}"


def success_events(analysis_id: int, path: str, result: Any, producer: str, finished: float | None = None,
                   created_ms: int | None = None) -> list[Event]:
    """One scte35 event per result["scte35"][i] (KeyError if the key is missing: legacy fails the analysis then too),
    then the done event."""
    now = finished if finished is not None else time.time()
    events = []
    for i, event in enumerate(result["scte35"]):
        ts = event.get("timestamp", now) if isinstance(event, dict) else now
        events.append(_envelope("si.scte35.event", scte35_key(analysis_id, i, created_ms), ts, path, producer,
                                {"origin": "file", "analysis_id": analysis_id, "path": path, "event": event}))
    events.append(done_event(analysis_id, path, "complete", None, len(events), producer, now))
    return events


def failure_events(analysis_id: int, path: str, error: str, producer: str, finished: float | None = None) -> list[Event]:
    return [done_event(analysis_id, path, "failed", error, 0, producer, finished)]
