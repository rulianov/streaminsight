"""PostgreSQL access (psycopg 3). The queue is the `jobs` table: claim with FOR UPDATE SKIP LOCKED.

One short-lived connection per operation (the job rate is tiny; the API has two replicas and the worker
one heartbeat connection). `doc` holds exactly the legacy job dict, so the API returns it unchanged.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Jsonb

MAX_QUEUED = 40            # same cap as streamscope.pq_jobs.MAX_QUEUED
QUEUE_FULL = "too many comparisons are waiting; wait for some to finish"
SCHEMA_VERSION = 1
ID_RE = re.compile(r"[0-9]{10}-[0-9a-f]{8}")
# Keys that live only in the worker process and are never stored.
TRANSIENT_KEYS = ("cancel",)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs (
  id           text PRIMARY KEY CHECK (id ~ '^[0-9]{10}-[0-9a-f]{8}$'),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  created      double precision NOT NULL,
  doc          jsonb NOT NULL,
  worker       text,
  heartbeat_at timestamptz,
  attempts     int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs (status, created);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""

CLAIM_SQL = """
UPDATE jobs SET status='running', worker=%(pod)s, heartbeat_at=now(),
       doc = doc || jsonb_build_object('status','running','started',extract(epoch from now())::float8,'progress',0.0)
WHERE id = (SELECT id FROM jobs WHERE status='queued' ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING doc
"""

HEARTBEAT_SQL = """
UPDATE jobs SET heartbeat_at=now(), doc=jsonb_set(doc,'{progress}',to_jsonb(%(p)s::float8))
WHERE id=%(id)s AND worker=%(pod)s AND status='running'
"""

REAP_REQUEUE_SQL = """
UPDATE jobs SET status='queued', worker=NULL, heartbeat_at=NULL, attempts=attempts+1,
       doc = doc || '{"status":"queued","progress":0.0}'::jsonb
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s) AND attempts+1 < %(max)s
RETURNING id
"""

REAP_FAIL_SQL = """
UPDATE jobs SET status='failed', worker=NULL, attempts=attempts+1,
       doc = doc || jsonb_build_object('status','failed','finished',extract(epoch from now())::float8,
             'error','the comparison worker stopped unexpectedly ' || (attempts+1) || ' times')
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s)
RETURNING id
"""


class QueueFull(ValueError):
    def __init__(self) -> None:
        super().__init__(QUEUE_FULL)


def _clean(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k not in TRANSIENT_KEYS}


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
            conn.execute("SELECT pg_advisory_lock(727101)")
            try:
                conn.execute(SCHEMA_SQL)
            finally:
                conn.execute("SELECT pg_advisory_unlock(727101)")
            return conn.execute("SELECT max(v) FROM schema_version").fetchone()[0]

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1 FROM jobs LIMIT 1")

    # ------------------------------------------------------------------ API side
    def active_statuses(self) -> dict[str, dict[str, str]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT id, status FROM jobs WHERE status IN ('queued','running')").fetchall()
        return {i: {"status": s} for i, s in rows}

    def insert_jobs(self, docs: list[dict[str, Any]], max_queued: int = MAX_QUEUED) -> None:
        """All-or-nothing; re-checks the queue cap under a table lock (two API replicas can race)."""
        if not docs:
            return
        with self._conn() as conn, conn.transaction():
            conn.execute("LOCK TABLE jobs IN SHARE ROW EXCLUSIVE MODE")
            active = conn.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            if active + len(docs) > max_queued:
                raise QueueFull()
            for doc in docs:
                conn.execute("INSERT INTO jobs (id, status, created, doc) VALUES (%s, %s, %s, %s)",
                             (doc["id"], doc["status"], doc["created"], Jsonb(_clean(doc))))

    def list_docs(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [r[0] for r in conn.execute("SELECT doc FROM jobs ORDER BY created DESC, id DESC").fetchall()]

    def get_doc(self, job_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT doc FROM jobs WHERE id=%s", (job_id,)).fetchone()
        return row[0] if row else None

    def delete(self, job_id: str) -> str | None:
        """Returns the previous status, or None when there was no such job."""
        with self._conn() as conn:
            row = conn.execute("DELETE FROM jobs WHERE id=%s RETURNING status", (job_id,)).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ comparison sets (cycle 20 W4), in-use
    def batch_name(self, batch: str) -> str | None:
        """Name of an existing set, None when no job has this batch id."""
        with self._conn() as conn:
            row = conn.execute("SELECT coalesce(doc->>'batch_name','') FROM jobs WHERE doc->>'batch'=%s "
                               "ORDER BY created LIMIT 1", (batch,)).fetchone()
        return row[0] if row else None

    def batch_ids(self, batch: str) -> list[str]:
        with self._conn() as conn:
            return [r[0] for r in conn.execute("SELECT id FROM jobs WHERE doc->>'batch'=%s ORDER BY id",
                                               (batch,)).fetchall()]

    def rename_batch(self, batch: str, name: str) -> list[str]:
        """Sets doc.batch_name on every job of the set; returns their ids (empty: no such set)."""
        with self._conn() as conn:
            rows = conn.execute("UPDATE jobs SET doc = jsonb_set(doc, '{batch_name}', to_jsonb(%s::text)) "
                                "WHERE doc->>'batch'=%s RETURNING id", (name, batch)).fetchall()
        return sorted(r[0] for r in rows)

    def active_using(self, paths: list[str]) -> list[str]:
        """Queued or running jobs whose reference or output path is one of `paths`."""
        with self._conn() as conn:
            rows = conn.execute("SELECT id FROM jobs WHERE status IN ('queued','running') "
                                "AND (doc->'reference'->>'path' = ANY(%s) OR doc->'output'->>'path' = ANY(%s)) "
                                "ORDER BY id", (list(paths), list(paths))).fetchall()
        return [r[0] for r in rows]

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        """Running jobs whose worker stopped heartbeating: re-queue, or fail once attempts are used up."""
        params = {"stale": float(stale_s), "max": int(max_attempts)}
        with self._conn() as conn, conn.transaction():
            requeued = [r[0] for r in conn.execute(REAP_REQUEUE_SQL, params).fetchall()]
            failed = [r[0] for r in conn.execute(REAP_FAIL_SQL, params).fetchall()]
        return requeued, failed

    # ------------------------------------------------------------------ worker side
    def claim(self, pod: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(CLAIM_SQL, {"pod": pod}).fetchone()
        return row[0] if row else None

    def heartbeat(self, job_id: str, pod: str, progress: float) -> bool:
        """False when the row is gone or no longer ours (deleted = cancel, or reaped)."""
        with self._conn() as conn:
            return conn.execute(HEARTBEAT_SQL, {"id": job_id, "pod": pod, "p": float(progress)}).rowcount == 1

    def save_from_worker(self, job: dict[str, Any], pod: str) -> bool:
        """Final state written by the run loop (complete / failed / re-queued on SIGTERM).
        The set name is kept from the row: a rename while the job ran must survive the worker's final save."""
        doc = _clean(job)
        queued = doc["status"] == "queued"
        with self._conn() as conn:
            return conn.execute(
                "UPDATE jobs SET status=%(s)s, "
                "doc = CASE WHEN jobs.doc ? 'batch_name' "
                "THEN %(d)s || jsonb_build_object('batch_name', jobs.doc->'batch_name') ELSE %(d)s END, "
                "worker = CASE WHEN %(q)s THEN NULL ELSE worker END, "
                "heartbeat_at = CASE WHEN %(q)s THEN NULL ELSE heartbeat_at END "
                "WHERE id=%(id)s AND worker=%(pod)s",
                {"s": doc["status"], "d": Jsonb(doc), "q": queued, "id": doc["id"], "pod": pod}).rowcount == 1

    def release(self, job_id: str, pod: str) -> bool:
        """Give a still-running job back to the queue (worker is stopping). Does not count as an attempt."""
        with self._conn() as conn:
            return conn.execute(
                "UPDATE jobs SET status='queued', worker=NULL, heartbeat_at=NULL, "
                "doc = doc || '{\"status\":\"queued\",\"progress\":0.0}'::jsonb "
                "WHERE id=%s AND worker=%s AND status='running'", (job_id, pod)).rowcount == 1
