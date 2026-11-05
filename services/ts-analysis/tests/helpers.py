"""Shared test helpers: store factories (memory always, PostgreSQL when available)."""
from __future__ import annotations

import os
import tempfile
import uuid
from typing import Any

from .memory_store import MemoryStore

_PG: dict[str, Any] = {}


def pg_url() -> str | None:
    """URL of a PostgreSQL for tests: TA_TEST_DB_URL, else a throwaway server from the optional `pgserver` package."""
    if "url" in _PG:
        return _PG["url"]
    url = os.environ.get("TA_TEST_DB_URL")
    if not url:
        try:
            import pgserver
            _PG["server"] = pgserver.get_server(tempfile.mkdtemp(prefix="ta-test-pg-"))
            url = _PG["server"].get_uri()
        except Exception:
            url = None
    _PG["url"] = url
    return url


def _exec(store: Any, sql: str, params: tuple = ()) -> None:
    with store._conn() as conn:
        conn.execute(sql, params)


def _one(store: Any, sql: str, params: tuple = ()) -> Any:
    with store._conn() as conn:
        return conn.execute(sql, params).fetchone()[0]


def PgTestStore(id_base: int = 1_000_000):
    """PgStore on a throwaway schema, plus the same test hooks as MemoryStore."""
    from ts_analysis.store import PgStore
    schema = "test_" + uuid.uuid4().hex[:10]
    store = PgStore(pg_url(), schema, id_base)
    store.migrate()
    store.age_heartbeat = lambda i, seconds: _exec(
        store, "UPDATE analyses SET heartbeat_at = heartbeat_at - make_interval(secs => %s) WHERE id=%s", (seconds, i))
    store.attempts = lambda i: _one(store, "SELECT attempts FROM analyses WHERE id=%s", (i,))
    store.claim_created_ms = lambda i: _one(store, "SELECT (extract(epoch from created) * 1000)::bigint FROM analyses WHERE id=%s", (i,))
    store.status_of = lambda i: _one(store, "SELECT status FROM analyses WHERE id=%s", (i,))
    store.set_row = lambda i, **f: [_exec(store, f"UPDATE analyses SET {k}=%s WHERE id=%s", (v, i)) for k, v in f.items()]

    def seed(ts, path, status, result=None, error=None, progress=None):
        return _one(store, "INSERT INTO analyses (ts,path,status,result,error,progress) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                    (ts, path, status, result, error, progress))
    store.seed = seed
    store.drop = lambda: _exec(store, f'DROP SCHEMA "{schema}" CASCADE')
    return store


def store_kinds() -> list[str]:
    return ["memory"] + (["pg"] if pg_url() else [])


def make_store(kind: str, id_base: int = 1_000_000) -> Any:
    return MemoryStore(id_base) if kind == "memory" else PgTestStore(id_base)


def serve(handler_cls):
    """Start a ThreadingHTTPServer on a free port; returns (httpd, port)."""
    import threading
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    return httpd, httpd.server_address[1]


def http(port, method, path, body=None, raw=None, headers=None):
    """-> (status, lower-cased headers, payload bytes)"""
    import http.client
    import json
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
