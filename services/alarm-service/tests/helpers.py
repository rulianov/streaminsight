"""Shared test helpers. The store tests need PostgreSQL: AL_TEST_DB_URL (a throwaway schema `test_*` is created per test and dropped),
else they are skipped. The cycle 7 tester passes the real `alarms` database through a Secret; locally any PostgreSQL works."""
from __future__ import annotations

import http.client
import json
import os
import threading
import unittest
import re
import uuid
from pathlib import Path
from http.server import ThreadingHTTPServer
from typing import Any

from alarm_service.ingest import Delivered, StreamInfo
from alarm_service.store import PgStore

PG_URL = os.environ.get("AL_TEST_DB_URL")
needs_pg = unittest.skipUnless(PG_URL, "AL_TEST_DB_URL is not set (PostgreSQL needed)")


def make_store(id_base: int = 1_000_000_000) -> PgStore:
    schema = "test_" + uuid.uuid4().hex[:10]
    store = PgStore(PG_URL, schema, id_base, producer="alarm-service@test")
    store.migrate()
    store.drop = lambda: _drop(store, schema)               # type: ignore[attr-defined]
    return store


def _drop(store: PgStore, schema: str) -> None:
    with store._conn() as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def raised_env(rid: int, ts: float, stream_id: str = "S1", priority: int = 2, code: str = "NO_SIGNAL", message: str = "m",
               pid: int | None = None, value: float | None = None, origin: str = "legacy", shadow: bool = False) -> bytes:
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-core/alarms/{rid}/{ts!r}")) if origin == "legacy" else str(uuid.uuid4())
    data = {"origin": origin, "priority": priority, "code": code, "message": message, "pid": pid, "value": value,
            "acknowledged": 0, "shadow": shadow, "bridged_at": ts}
    if origin == "legacy":
        data["legacy_id"] = rid
    return json.dumps({"schema": "si.alarm.raised", "v": 1, "id": event_id, "ts": ts, "source_id": stream_id,
                       "producer": "legacy-bridge@test" if origin == "legacy" else "probe-worker@test", "data": data}).encode()


def sync_env(from_id: int, to_id: int, upto_id: int, rows: list[list], floor_ts: float = 0.0, window_start_ts: float = 0.0) -> bytes:
    return json.dumps({"schema": "si.alarm.sync", "v": 1, "id": str(uuid.uuid4()), "ts": 1.0, "source_id": "legacy-core",
                       "producer": "legacy-bridge@test",
                       "data": {"origin": "legacy", "request_id": "r", "window_start_ts": window_start_ts, "floor_ts": floor_ts,
                                "upto_id": upto_id, "from_id": from_id, "to_id": to_id, "rows": rows}}).encode()


def row_list(rid: int, ts: float, stream_id: str = "S1", priority: int = 2, code: str = "NO_SIGNAL", message: str = "m",
             pid: int | None = None, value: float | None = None) -> list:
    return [rid, ts, stream_id, priority, code, message, pid, value, 0]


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

    def add(self, subject: str, data: bytes) -> int:
        self.stream.append((subject, data))
        return self.first_seq + len(self.stream) - 1

    def stream_info(self) -> StreamInfo:
        return StreamInfo(self.first_seq, self.first_seq + len(self.stream) - 1 if self.stream else self.first_seq - 1)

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


def serve(handler_cls: type) -> tuple[ThreadingHTTPServer, int]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    return httpd, httpd.server_address[1]


def http_call(port: int, method: str, path: str, body: Any = None, raw: bytes | None = None, headers: dict[str, str] | None = None):
    """-> (status, lower-cased headers, payload bytes)"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = raw if raw is not None else (json.dumps(body) if body is not None else None)
    h = {"Content-Type": "application/json"} if data else {}
    h.update(headers or {})
    conn.request(method, path, body=data, headers=h)
    resp = conn.getresponse()
    payload = resp.read()
    out = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, out, payload


def check_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """The JSON Schema subset used by api/events/*.schema.json: type, const, enum, required, properties, items, pattern, minItems."""

    errors: list[str] = []
    types = {"string": str, "integer": int, "number": (int, float), "object": dict, "array": list, "boolean": bool, "null": type(None)}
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
