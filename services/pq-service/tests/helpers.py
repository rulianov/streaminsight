"""Shared test helpers: job docs, store factories (memory always, PostgreSQL when available)."""
from __future__ import annotations

import os
import tempfile
import time
import uuid
from typing import Any

from .memory_store import MemoryStore

_PG: dict[str, Any] = {}


def job_doc(created: float | None = None, **extra: Any) -> dict[str, Any]:
    created = time.time() if created is None else created
    jid = f"{int(created)}-{uuid.uuid4().hex[:8]}"
    side = lambda n: {"path": f"/var/lib/streamscope/pq/{n}.mov", "name": f"{n}.mov", "stream": 0, "scan": "auto"}
    doc = {"id": jid, "status": "queued", "progress": 0.0, "created": created, "reference": side("ref"),
           "output": side("out"), "model": "hd", "max_duration_s": 3600, "manual_offset_s": None, "extended": False}
    doc.update(extra)
    return doc


def pg_url() -> str | None:
    """URL of a PostgreSQL for tests: PQ_TEST_DB_URL, else a throwaway server from the optional `pgserver` package."""
    if "url" in _PG:
        return _PG["url"]
    url = os.environ.get("PQ_TEST_DB_URL")
    if not url:
        try:
            import pgserver
            _PG["server"] = pgserver.get_server(tempfile.mkdtemp(prefix="pq-test-pg-"))
            url = _PG["server"].get_uri()
        except Exception:
            url = None
    _PG["url"] = url
    return url


class PgTestStore:
    """PgStore on a throwaway schema, plus the same test hooks as MemoryStore."""

    def __new__(cls):
        import psycopg
        from pq_service.store import PgStore
        schema = "test_" + uuid.uuid4().hex[:10]
        store = PgStore(pg_url(), schema)
        store.migrate()
        store.age_heartbeat = lambda job_id, seconds: [_exec(
            store, f"UPDATE {table} SET heartbeat_at = heartbeat_at - make_interval(secs => %s) WHERE id=%s",
            (seconds, job_id)) for table in ("jobs", "reports")]
        store.attempts = lambda job_id: _one(store, "SELECT attempts FROM jobs WHERE id=%s", (job_id,))
        store.drop = lambda: _exec(store, f'DROP SCHEMA "{schema}" CASCADE', ())
        return store


def _exec(store: Any, sql: str, params: tuple) -> None:
    with store._conn() as conn:
        conn.execute(sql, params)


def _one(store: Any, sql: str, params: tuple) -> Any:
    with store._conn() as conn:
        return conn.execute(sql, params).fetchone()[0]


def store_kinds() -> list[str]:
    return ["memory"] + (["pg"] if pg_url() else [])


def make_store(kind: str) -> Any:
    return MemoryStore() if kind == "memory" else PgTestStore()
