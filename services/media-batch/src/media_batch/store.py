"""PostgreSQL access (psycopg 3). The queue is the `jobs` table: claim with FOR UPDATE SKIP LOCKED.

One short-lived connection per operation (the job rate is tiny). `doc` holds exactly the legacy job dict, so the API
returns it unchanged. Results are files on the shared volume, never rows (as in the monolith).

Request flows (check, limit, insert) run in `locked(name)`: one transaction under pg_advisory_xact_lock(hashtext(name)).
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Jsonb

SCHEMA_VERSION = 1
KEY_RE = re.compile(r"[a-f0-9]{64}|[a-f0-9]{40}")        # sha256 (align, captions) or sha1 (audio)
MEDIA_TASKS = ("align", "captions")
REAPED_TEXT = "the media worker stopped unexpectedly {n} times"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs (
  key          text PRIMARY KEY CHECK (key ~ '^([a-f0-9]{64}|[a-f0-9]{40})$'),
  task         text NOT NULL CHECK (task IN ('align','captions','audio')),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  params       jsonb NOT NULL,
  doc          jsonb NOT NULL,
  created      timestamptz NOT NULL DEFAULT now(),
  worker       text, heartbeat_at timestamptz, attempts int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_task_status_created ON jobs (task, status, created);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""

# An audio job keeps doc.status='running' while the column says queued (legacy never exposes `queued` for audio).
CLAIM_SQL = """
UPDATE jobs SET status='running', worker=%(pod)s, heartbeat_at=now(),
       doc = CASE WHEN task='audio' THEN doc ELSE doc || '{"status":"running"}'::jsonb END
WHERE key = (SELECT key FROM jobs WHERE status='queued' AND task = ANY(%(tasks)s)
             ORDER BY created, key LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING key, task, params, doc
"""

HEARTBEAT_SQL = """
UPDATE jobs SET heartbeat_at=now(), doc=jsonb_set(doc,'{progress}',to_jsonb(%(p)s::float8))
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

COMPLETE_SQL = """
UPDATE jobs SET status='complete', heartbeat_at=now(),
       doc = doc || CASE WHEN task='audio' THEN '{"status":"complete","progress":1.0}'::jsonb
                         ELSE '{"status":"complete","progress":1}'::jsonb END
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

FAIL_SQL = """
UPDATE jobs SET status='failed', heartbeat_at=now(), doc = doc || jsonb_build_object('status','failed','error',%(err)s::text)
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

RELEASE_SQL = """
UPDATE jobs SET status='queued', worker=NULL, heartbeat_at=NULL,
       doc = CASE WHEN task='audio' THEN doc || '{"progress":0.0}'::jsonb
                  ELSE doc || '{"status":"queued","progress":0}'::jsonb END
WHERE key=%(key)s AND worker=%(pod)s AND status='running'
"""

REAP_REQUEUE_SQL = """
UPDATE jobs SET status='queued', worker=NULL, heartbeat_at=NULL, attempts=attempts+1,
       doc = CASE WHEN task='audio' THEN doc || '{"progress":0.0}'::jsonb
                  ELSE doc || '{"status":"queued","progress":0}'::jsonb END
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s) AND attempts+1 < %(max)s
RETURNING key
"""

REAP_FAIL_SQL = """
UPDATE jobs SET status='failed', worker=NULL, attempts=attempts+1,
       doc = doc || jsonb_build_object('status','failed','error','the media worker stopped unexpectedly ' || (attempts+1) || ' times')
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s)
RETURNING key
"""

UPSERT_SQL = """
INSERT INTO jobs (key, task, status, params, doc) VALUES (%(key)s, %(task)s, 'queued', %(params)s, %(doc)s)
ON CONFLICT (key) DO UPDATE SET status='queued', params=EXCLUDED.params, doc=EXCLUDED.doc, created=now(),
       worker=NULL, heartbeat_at=NULL, attempts=0
WHERE jobs.status IN ('failed','complete')
RETURNING key
"""


class Tx:
    """Operations valid inside `PgStore.locked(...)`."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def row(self, key: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT task, status, doc FROM jobs WHERE key=%s", (key,)).fetchone()
        return {"task": r[0], "status": r[1], "doc": r[2]} if r else None

    def active_media(self) -> int:
        return self.conn.execute("SELECT count(*) FROM jobs WHERE task = ANY(%s) AND status IN ('queued','running')",
                                 (list(MEDIA_TASKS),)).fetchone()[0]

    def upsert(self, key: str, task: str, params: dict[str, Any], doc: dict[str, Any]) -> bool:
        """Queue the job; a failed or complete row is replaced, a queued or running one is left alone (False)."""
        return self.conn.execute(UPSERT_SQL, {"key": key, "task": task, "params": Jsonb(params),
                                              "doc": Jsonb(doc)}).fetchone() is not None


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
            conn.execute("SELECT pg_advisory_lock(727102)")
            try:
                conn.execute(SCHEMA_SQL)
            finally:
                conn.execute("SELECT pg_advisory_unlock(727102)")
            return conn.execute("SELECT max(v) FROM schema_version").fetchone()[0]

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1 FROM jobs LIMIT 1")

    # ------------------------------------------------------------------ API side
    @contextmanager
    def locked(self, name: str) -> Iterator[Tx]:
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
            yield Tx(conn)

    def get_doc(self, key: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT doc FROM jobs WHERE key=%s", (key,)).fetchone()
        return row[0] if row else None

    def active_keys(self) -> list[str]:
        """Queued or running jobs (cycle 24: their results are never offered for removal)."""
        with self._conn() as conn:
            return [r[0] for r in conn.execute("SELECT key FROM jobs WHERE status IN ('queued','running')")]

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        """Running jobs whose worker stopped heartbeating: re-queue, or fail once attempts are used up."""
        params = {"stale": float(stale_s), "max": int(max_attempts)}
        with self._conn() as conn, conn.transaction():
            requeued = [r[0] for r in conn.execute(REAP_REQUEUE_SQL, params).fetchall()]
            failed = [r[0] for r in conn.execute(REAP_FAIL_SQL, params).fetchall()]
        return requeued, failed

    # ------------------------------------------------------------------ worker side
    def claim(self, pod: str, tasks: tuple[str, ...]) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(CLAIM_SQL, {"pod": pod, "tasks": list(tasks)}).fetchone()
        return {"key": row[0], "task": row[1], "params": row[2], "doc": row[3]} if row else None

    def heartbeat(self, key: str, pod: str, progress: float) -> bool:
        """False when the row is gone or no longer ours (reaped)."""
        with self._conn() as conn:
            return conn.execute(HEARTBEAT_SQL, {"key": key, "pod": pod, "p": float(progress)}).rowcount == 1

    def complete(self, key: str, pod: str) -> bool:
        with self._conn() as conn:
            return conn.execute(COMPLETE_SQL, {"key": key, "pod": pod}).rowcount == 1

    def fail(self, key: str, pod: str, error: str) -> bool:
        with self._conn() as conn:
            return conn.execute(FAIL_SQL, {"key": key, "pod": pod, "err": error}).rowcount == 1

    def release(self, key: str, pod: str) -> bool:
        """Give a still-running job back to the queue (worker is stopping). Does not count as an attempt."""
        with self._conn() as conn:
            return conn.execute(RELEASE_SQL, {"key": key, "pod": pod}).rowcount == 1
