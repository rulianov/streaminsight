"""Shared test helpers. The store/handler tests need PostgreSQL: SC_TEST_DB_URL (a throwaway schema `test_*` is created per test and
dropped), else they are skipped. The cycle 8 tester passes the real `scte35` database through a Secret; locally any PostgreSQL works
(for example pgserver in a venv)."""
from __future__ import annotations

import http.client
import json
import os
import random
import re
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from scte35_service.ingest import Delivered, StreamInfo
from scte35_service.store import PgStore

PG_URL = os.environ.get("SC_TEST_DB_URL")
needs_pg = unittest.skipUnless(PG_URL, "SC_TEST_DB_URL is not set (PostgreSQL needed)")


def make_store(id_base: int = 1_000_000_000) -> PgStore:
    schema = "test_" + uuid.uuid4().hex[:10]
    store = PgStore(PG_URL, schema, id_base)
    store.migrate()
    store.drop = lambda: _drop(store, schema)               # type: ignore[attr-defined]
    return store


def _drop(store: PgStore, schema: str) -> None:
    store.close()                                     # the pooled read connections
    with store._conn() as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def sample_event(ts: float, rng: random.Random | None = None, command: str | None = None, pid: int | None = 1010, **extra: Any) -> dict:
    """An event shaped like Analyzer._scte35 / psi.decode_scte35 output (keys that matter for the filters)."""
    rng = rng or random.Random(1)
    command = command or rng.choice(["time_signal", "splice_insert", "splice_null"])
    event: dict[str, Any] = {
        "table_id": 252, "command": command, "crc_ok": True, "crc32": "0x1234ABCD", "pid": pid, "program_number": 1, "packet": 99,
        "byte_offset": 18612, "stream_time_s": 12.5, "timestamp": ts,
        "summary": {"event_id": rng.choice([None, 7, 4242, 1 << 33]), "pts_time": rng.choice([None, 90000, 8100000]), "preroll_s": 4.0},
        "detail": {"splice_immediate": rng.random() < 0.3, "out_of_network": rng.random() < 0.5},
        "descriptors": [],
    }
    if rng.random() < 0.7:
        type_id = rng.choice([0x34, 0x35, 0x30, 0x31, 0x10])
        names = {0x34: "Provider Placement Opportunity Start", 0x35: "Provider Placement Opportunity End",
                 0x30: "Provider Advertisement Start", 0x31: "Provider Advertisement End", 0x10: "Program Start"}
        event["descriptors"] = [{"tag": 2, "identifier": "CUEI", "segmentation_type_id": type_id,
                                 "segmentation_type_hex": f"0x{type_id:02X}", "segmentation_type": names[type_id]},
                                {"tag": 0, "note": "avail"}]
    event.update(extra)
    return event


def legacy_event_env(row_id: int, ts: float, stream_id: str, event: dict | None, command: str | None = None, event_id: Any = "auto",
                     pts_time: Any = "auto", data_text: str | None = None, producer: str = "legacy-bridge@test") -> bytes:
    """What legacy-bridge 1.1.0 publishes for a scte35 row (envelopes.raised + tables._scte35_data)."""
    summary = (event or {}).get("summary", {})
    columns = {"command": command or (event or {}).get("command", "unknown"),
               "event_id": summary.get("event_id") if event_id == "auto" else event_id,
               "pts_time": summary.get("pts_time") if pts_time == "auto" else pts_time}
    data = {"origin": "file" if stream_id.startswith("file:") else "live", "legacy_id": row_id, "analysis_id": None, "path": None,
            "columns": columns, "event": event, "shadow": False, "bridged_at": ts}
    if event is None:
        data["data_text"] = data_text
    return json.dumps({"schema": "si.scte35.event", "v": 1,
                       "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-core/scte35/{row_id}/{ts!r}")), "ts": ts,
                       "source_id": stream_id, "producer": producer, "data": data}, separators=(",", ":")).encode()


def analysis_event_env(analysis_id: int, i: int, event: dict, stream_id: str = "file:clip.ts", path: str = "/media/clip.ts",
                       ts: float | None = None, producer: str = "ts-analysis@test") -> bytes:
    """What ts-analysis publishes (events.success_events)."""
    key = f"ts-analysis/{analysis_id}/scte35/{i}"
    return json.dumps({"schema": "si.scte35.event", "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
                       "ts": ts if ts is not None else event.get("timestamp", 0.0), "source_id": stream_id, "producer": producer,
                       "data": {"origin": "file", "analysis_id": analysis_id, "path": path, "event": event}},
                      separators=(",", ":")).encode()


def probe_event_env(event: dict, stream_id: str = "probe-1", shadow: bool = False, event_uuid: str | None = None,
                    producer: str = "probe-worker@test") -> bytes:
    return json.dumps({"schema": "si.scte35.event", "v": 1, "id": event_uuid or str(uuid.uuid4()), "ts": event.get("timestamp", 1.0),
                       "source_id": stream_id, "producer": producer,
                       "data": {"origin": "live", "event": event, "shadow": shadow}}, separators=(",", ":")).encode()


def sync_env(from_id: int, to_id: int, upto_id: int, rows: list[list], floor_ts: float = 0.0, window_start_ts: float = 0.0,
             request_id: str = "r") -> bytes:
    return json.dumps({"schema": "si.scte35.sync", "v": 1, "id": str(uuid.uuid4()), "ts": 1.0, "source_id": "legacy-core",
                       "producer": "legacy-bridge@test",
                       "data": {"origin": "legacy", "request_id": request_id, "window_start_ts": window_start_ts, "floor_ts": floor_ts,
                                "upto_id": upto_id, "from_id": from_id, "to_id": to_id, "rows": rows}}).encode()


def row_list(row_id: int, ts: float, stream_id: str, event: dict, command: str | None = None) -> list:
    s = event.get("summary", {})
    return [row_id, ts, stream_id, command or event.get("command", "unknown"), s.get("event_id"), s.get("pts_time"), json.dumps(event)]


class FakeSource:
    """In-memory stand-in for NatsSource: a list of (subject, data) is the stream; seq = index + 1."""

    def __init__(self, first_seq: int = 1) -> None:
        self.stream: list[tuple[str, bytes]] = []
        self.first_seq = first_seq
        self.cursor = 0
        self.started: list[int] = []
        self.requests: list[tuple[str, dict]] = []
        self.reply: bytes | Exception = json.dumps({"accepted": True, "window_start_ts": 500.0}).encode()
        self.stopped = 0
        self.foreign = 0           # retained messages of other subjects (alarms, analysis.done) in the same stream

    def add(self, subject: str, data: bytes) -> int:
        self.stream.append((subject, data))
        return self.first_seq + len(self.stream) - 1

    def stream_info(self) -> StreamInfo:
        return StreamInfo(self.first_seq, self.first_seq + len(self.stream) - 1 if self.stream else self.first_seq - 1,
                          len(self.stream) + self.foreign, len(self.stream))

    def start(self, from_seq: int) -> None:
        self.started.append(from_seq)
        self.cursor = max(from_seq, self.first_seq)

    def stop(self) -> None:
        self.stopped += 1

    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]:
        out = []
        while len(out) < max_n and self.cursor - self.first_seq < len(self.stream):
            subject, data = self.stream[self.cursor - self.first_seq]
            out.append(Delivered(subject, self.cursor, data))
            self.cursor += 1
        return out

    def pending(self) -> int:
        return self.first_seq + len(self.stream) - self.cursor

    def request(self, subject: str, payload: bytes, timeout: float) -> bytes:
        self.requests.append((subject, json.loads(payload)))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class QuietServer(ThreadingHTTPServer):
    """An exception escaping a handler (the monolith's OverflowError case) drops the connection; keep the traceback out of the test log."""
    dropped = 0

    def handle_error(self, request, client_address) -> None:      # noqa: ANN001
        self.dropped += 1


def serve(handler_cls: type) -> tuple[ThreadingHTTPServer, int]:
    httpd = QuietServer(("127.0.0.1", 0), handler_cls)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    return httpd, httpd.server_address[1]


def http_call(port: int, method: str, path: str, body: Any = None, raw: bytes | None = None, headers: dict[str, str] | None = None,
              dropped_ok: bool = False):
    """-> (status, lower-cased headers, payload bytes); with dropped_ok a connection closed without a response returns (None, {}, b'')."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    data = raw if raw is not None else (json.dumps(body) if body is not None else None)
    h = {"Content-Type": "application/json"} if data else {}
    h.update(headers or {})
    try:
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        payload = resp.read()
    except (http.client.RemoteDisconnected, ConnectionError):
        conn.close()
        if dropped_ok:
            return None, {}, b""
        raise
    out ={k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, out, payload


def check_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """The JSON Schema subset used by api/events/*.schema.json: type, const, enum, required, properties, items, pattern, minItems, oneOf."""
    errors: list[str] = []
    types = {"string": str, "integer": int, "number": (int, float), "object": dict, "array": list, "boolean": bool, "null": type(None)}
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not check_schema(instance, sub, path))
        if matches != 1:
            return [f"{path}: matches {matches} of the oneOf alternatives"]
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        ok = any(isinstance(instance, types[n]) and not (n in ("integer", "number") and isinstance(instance, bool)) for n in names)
        if not ok:
            return [f"{path}: expected {names}, got {type(instance).__name__}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum")
    if "pattern" in schema and isinstance(instance, str) and not re.search(schema["pattern"], instance):
        errors.append(f"{path}: {instance!r} does not match {schema['pattern']}")
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing {key}")
        for key in schema.get("forbidden", []):
            if key in instance and instance[key] is not None:
                errors.append(f"{path}: {key} must be absent")
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                errors += check_schema(instance[key], sub, f"{path}.{key}")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{path}: too few items")
        if "items" in schema:
            for i, item in enumerate(instance):
                errors += check_schema(item, schema["items"], f"{path}[{i}]")
    return errors


def load_schema(name: str) -> dict[str, Any]:
    here = Path(__file__).resolve().parent.parent / "api" / "events" / name
    return json.loads(here.read_text())
