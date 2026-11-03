"""Shared test helpers: store factories (memory always, PostgreSQL when available), media-file fixtures."""
from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
from typing import Any

from .memory_store import MemoryStore

_PG: dict[str, Any] = {}


def pg_url() -> str | None:
    """URL of a PostgreSQL for tests: MB_TEST_DB_URL, else a throwaway server from the optional `pgserver` package."""
    if "url" in _PG:
        return _PG["url"]
    url = os.environ.get("MB_TEST_DB_URL")
    if not url:
        try:
            import pgserver
            _PG["server"] = pgserver.get_server(tempfile.mkdtemp(prefix="mb-test-pg-"))
            url = _PG["server"].get_uri()
        except Exception:
            url = None
    _PG["url"] = url
    return url


class PgTestStore:
    """PgStore on a throwaway schema, plus the same test hooks as MemoryStore."""

    def __new__(cls):
        from media_batch.store import PgStore
        schema = "test_" + uuid.uuid4().hex[:10]
        store = PgStore(pg_url(), schema)
        store.migrate()
        store.age_heartbeat = lambda key, seconds: _exec(
            store, "UPDATE jobs SET heartbeat_at = heartbeat_at - make_interval(secs => %s) WHERE key=%s", (seconds, key))
        store.attempts = lambda key: _one(store, "SELECT attempts FROM jobs WHERE key=%s", (key,))
        store.status_of = lambda key: _one(store, "SELECT status FROM jobs WHERE key=%s", (key,))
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


def fake_key(seed: str, length: int = 64) -> str:
    return (hashlib.sha256(seed.encode()).hexdigest() * 2)[:length]
