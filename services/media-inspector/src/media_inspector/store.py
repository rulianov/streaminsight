"""PostgreSQL access (psycopg 3). The queue is the `proxy_jobs` table: claim with FOR UPDATE SKIP LOCKED.

One short-lived connection per operation (the proxy rate is tiny). `doc` holds exactly the legacy job dict
({"key","status":"running","progress"} while queued or running; "failed" adds "error"), so the API returns it unchanged.
The MP4 and its meta JSON are files on the shared volume, never rows: a `complete` row only means "worker finished".

Request flow (check, insert) runs in `locked(name)`: one transaction under pg_advisory_xact_lock(hashtext(name)).
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Jsonb

SCHEMA_VERSION = 1
KEY_RE = re.compile(r"[0-9a-f]{40}")
REAPED_TEXT = "the proxy worker stopped unexpectedly {n} times"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS proxy_jobs (
  key          text PRIMARY KEY CHECK (key ~ '^[0-9a-f]{40}$'),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  params       jsonb NOT NULL,
  doc          jsonb NOT NULL,
  created      timestamptz NOT NULL DEFAULT now(),
  worker       text, heartbeat_at timestamptz, attempts int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS proxy_jobs_status_created ON proxy_jobs (status, created);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""

# The doc stays "running" while the column says queued (legacy never exposes `queued` for proxies).
CLAIM_SQL = """
UPDATE proxy_jobs SET status='running', worker=%(pod)s, heartbeat_at=now()
WHERE key = (SELECT key FROM proxy_jobs WHERE status='queued' ORDER BY created, key LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING key, params, doc
"""

HEARTBEAT_SQL = """
UPDATE proxy_jobs SET heartbeat_at=now(), doc=jsonb_set(doc,'{progress}',to_jsonb(%(p)s::float8))
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

FINISH_SQL = """
UPDATE proxy_jobs SET status=%(status)s, heartbeat_at=now(), doc=%(doc)s
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

RELEASE_SQL = """
UPDATE proxy_jobs SET status='queued', worker=NULL, heartbeat_at=NULL, doc = doc || '{"progress":0.0}'::jsonb
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

REAP_REQUEUE_SQL = """
UPDATE proxy_jobs SET status='queued', worker=NULL, heartbeat_at=NULL, attempts=attempts+1,
       doc = doc || '{"progress":0.0}'::jsonb
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s) AND attempts+1 < %(max)s
RETURNING key
"""

REAP_FAIL_SQL = """
UPDATE proxy_jobs SET status='failed', worker=NULL, attempts=attempts+1,
       doc = doc || jsonb_build_object('status','failed','error','the proxy worker stopped unexpectedly ' || (attempts+1) || ' times')
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s)
RETURNING key
"""

UPSERT_SQL = """
INSERT INTO proxy_jobs (key, status, params, doc) VALUES (%(key)s, 'queued', %(params)s, %(doc)s)
ON CONFLICT (key) DO UPDATE SET status='queued', params=EXCLUDED.params, doc=EXCLUDED.doc, created=now(),
       worker=NULL, heartbeat_at=NULL, attempts=0
WHERE proxy_jobs.status IN ('failed','complete')
RETURNING key
"""


class Tx:
    """Operations valid inside `PgStore.locked(...)`."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def row(self, key: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT status, doc FROM proxy_jobs WHERE key=%s", (key,)).fetchone()
        return {"status": r[0], "doc": r[1]} if r else None

    def upsert(self, key: str, params: dict[str, Any], doc: dict[str, Any]) -> bool:
        """Queue the proxy; a failed or complete row is replaced, a queued or running one is left alone (False)."""
        return self.conn.execute(UPSERT_SQL, {"key": key, "params": Jsonb(params), "doc": Jsonb(doc)}).fetchone() is not None


class PgStore:
    def __init__(self, url: str, schema: str = "public", connect_timeout: int = 5) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid schema {schema!r}")
        self.url, self.schema, self.connect_timeout = url, schema, connect_timeout

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        conn = psycopg.connect(self.url, connect_timeout=self.connect_timeout, autocommit=True,
                               options=f"-c search_path={self.schema}")
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ schema / health
    def migrate(self) -> int:
        """Idempotent, expand-only. Safe to run concurrently (advisory lock)."""
        with self._conn() as conn:
            if self.schema != "public":
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            conn.execute("SELECT pg_advisory_lock(727104)")
            try:
                conn.execute(SCHEMA_SQL)
            finally:
                conn.execute("SELECT pg_advisory_unlock(727104)")
            return conn.execute("SELECT max(v) FROM schema_version").fetchone()[0]

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1 FROM proxy_jobs LIMIT 1")

    # ------------------------------------------------------------------ API side
    @contextmanager
    def locked(self, name: str) -> Iterator[Tx]:
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
            yield Tx(conn)

    def get_doc(self, key: str) -> dict[str, Any] | None:
        """Doc of a queued, running or failed row; None for no row and for `complete` (the file is the truth)."""
        with self._conn() as conn:
            row = conn.execute("SELECT doc FROM proxy_jobs WHERE key=%s AND status <> 'complete'", (key,)).fetchone()
        return row[0] if row else None

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        """Running proxies whose worker stopped heartbeating: re-queue, or fail once attempts are used up."""
        params = {"stale": float(stale_s), "max": int(max_attempts)}
        with self._conn() as conn, conn.transaction():
            requeued = [r[0] for r in conn.execute(REAP_REQUEUE_SQL, params).fetchall()]
            failed = [r[0] for r in conn.execute(REAP_FAIL_SQL, params).fetchall()]
        return requeued, failed

    # ------------------------------------------------------------------ worker side
    def claim(self, pod: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(CLAIM_SQL, {"pod": pod}).fetchone()
        return {"key": row[0], "params": row[1], "doc": row[2]} if row else None

    def heartbeat(self, key: str, pod: str, progress: float) -> bool:
        """False when the row is gone or no longer ours (reaped)."""
        with self._conn() as conn:
            return conn.execute(HEARTBEAT_SQL, {"key": key, "pod": pod, "p": float(progress)}).rowcount == 1

    def finish(self, key: str, pod: str, status: str, doc: dict[str, Any]) -> bool:
        """Record the end of the build (`complete` or `failed`) with the legacy job dict as doc."""
        if status not in ("complete", "failed"):
            raise ValueError(status)
        with self._conn() as conn:
            return conn.execute(FINISH_SQL, {"key": key, "pod": pod, "status": status, "doc": Jsonb(doc)}).rowcount == 1

    def release(self, key: str, pod: str) -> bool:
        """Give a still-running proxy back to the queue (worker is stopping). Does not count as an attempt."""
        with self._conn() as conn:
            return conn.execute(RELEASE_SQL, {"key": key, "pod": pod}).rowcount == 1
