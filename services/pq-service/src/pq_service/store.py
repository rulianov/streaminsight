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
SCHEMA_VERSION = 3
MOVED_KEEP = 5000      # streamscope.inbox.MOVED_KEEP
ID_RE = re.compile(r"[0-9]{10}-[0-9a-f]{8}")
# Keys that live only in the worker process and are never stored.
TRANSIENT_KEYS = ("cancel",)
# Cycle 28 (W3): live ETA fields published by the worker's progress line; cleared on claim / re-queue.
LIVE_KEYS = ("stage", "stage_started", "frames_done", "frames_total")
HISTORY_LIMIT = 20         # finished jobs the eta_hint median looks at
HISTORY_FETCH = 200         # rows read per (model, extended) before the finer key is applied
HISTORY_MIN = 2            # fewer matches: no hint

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

# Version 2 (cycle 20 W6): report templates and the report queue (same claim/heartbeat/reaper pattern as jobs).
SCHEMA_V2_SQL = """
CREATE TABLE IF NOT EXISTS report_templates (
  id      text PRIMARY KEY CHECK (id ~ '^tpl-[0-9a-f]{8}$'),
  name    text NOT NULL,
  doc     jsonb NOT NULL,
  created double precision NOT NULL,
  updated double precision NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS report_templates_name ON report_templates (lower(name));
CREATE TABLE IF NOT EXISTS reports (
  id           text PRIMARY KEY CHECK (id ~ '^[0-9]{10}-[0-9a-f]{8}$'),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  created      double precision NOT NULL,
  doc          jsonb NOT NULL,
  worker       text,
  heartbeat_at timestamptz,
  attempts     int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS reports_status_created ON reports (status, created);
CREATE TABLE IF NOT EXISTS report_state (k text PRIMARY KEY, v double precision NOT NULL);
INSERT INTO schema_version VALUES (2) ON CONFLICT DO NOTHING;
"""

# Version 3 (cycle 21 inbox fix): old -> new paths of files moved out of the PQ inbox (media-ingest moves them, this service
# rewrites its jobs); stale selections and links resolve through it (the monolith's <data>/inbox-moved.json).
SCHEMA_V3_SQL = """
CREATE TABLE IF NOT EXISTS moved_paths (old text PRIMARY KEY, new text NOT NULL, moved_at double precision NOT NULL);
CREATE INDEX IF NOT EXISTS moved_paths_new ON moved_paths (new);
CREATE INDEX IF NOT EXISTS moved_paths_moved_at ON moved_paths (moved_at);
INSERT INTO schema_version VALUES (3) ON CONFLICT DO NOTHING;
"""

CLAIM_SQL = """
UPDATE jobs SET status='running', worker=%(pod)s, heartbeat_at=now(),
       doc = doc || jsonb_build_object('status','running','started',extract(epoch from now())::float8,'progress',0.0)
WHERE id = (SELECT id FROM jobs WHERE status='queued' ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING doc
"""

# Cycle 28: the job queue's own claim (the report queue keeps CLAIM_SQL): clears the previous run's live fields and
# records the 1-based attempt (claims so far; the reaper bumps `attempts` on each re-queue).
JOB_CLAIM_SQL = """
UPDATE jobs SET status='running', worker=%(pod)s, heartbeat_at=now(),
       doc = (doc - ARRAY['stage','stage_started','frames_done','frames_total'])
             || jsonb_build_object('status','running','started',extract(epoch from now())::float8,'progress',0.0,
                                   'attempt',attempts+1)
WHERE id = (SELECT id FROM jobs WHERE status='queued' ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING doc
"""

# Cycle 28: merges the live fields; NULL parameters (an old worker, or a field not yet known) are stripped from the
# merged object, so they never overwrite or add a key.
HEARTBEAT_SQL = """
UPDATE jobs SET heartbeat_at=now(),
       doc = doc || jsonb_strip_nulls(jsonb_build_object('progress', %(p)s::float8, 'stage', %(stage)s::text,
             'stage_started', %(stage_started)s::float8, 'frames_done', %(frames_done)s::bigint,
             'frames_total', %(frames_total)s::bigint))
WHERE id=%(id)s AND worker=%(pod)s AND status='running'
"""

JOB_REAP_REQUEUE_SQL = """
UPDATE jobs SET status='queued', worker=NULL, heartbeat_at=NULL, attempts=attempts+1,
       doc = (doc - ARRAY['stage','stage_started','frames_done','frames_total','attempt'])
             || '{"status":"queued","progress":0.0}'::jsonb
WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s) AND attempts+1 < %(max)s
RETURNING id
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
                conn.execute(SCHEMA_V2_SQL)
                conn.execute(SCHEMA_V3_SQL)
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

    # ------------------------------------------------------------------ inbox relocation (cycle 21 fix, PqJobs.relocate)
    def running_using(self, paths: list[str]) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT id FROM jobs WHERE status='running' "
                                "AND (doc->'reference'->>'path' = ANY(%s) OR doc->'output'->>'path' = ANY(%s)) "
                                "ORDER BY id", (list(paths), list(paths))).fetchall()
        return [r[0] for r in rows]

    def relocate_jobs(self, old: str, new: str, name: str, moved_at: float) -> dict[str, list[str]]:
        """Every job whose reference/output path is `old` gets `new` (and `name`); records old -> new (chains follow).
        Returns {job id: [sides changed]}."""
        changed: dict[str, list[str]] = {}
        with self._conn() as conn, conn.transaction():
            for side in ("reference", "output"):
                rows = conn.execute(
                    f"UPDATE jobs SET doc = jsonb_set(doc, '{{{side}}}', (doc->'{side}') || "
                    "jsonb_build_object('path', %(new)s::text, 'name', %(name)s::text)) "
                    f"WHERE doc->'{side}'->>'path' = %(old)s RETURNING id", {"old": old, "new": new, "name": name}).fetchall()
                for (job_id,) in rows:
                    changed.setdefault(job_id, []).append(side)
            conn.execute("UPDATE moved_paths SET new=%s WHERE new=%s", (new, old))
            conn.execute("INSERT INTO moved_paths (old, new, moved_at) VALUES (%s, %s, %s) "
                         "ON CONFLICT (old) DO UPDATE SET new=EXCLUDED.new, moved_at=EXCLUDED.moved_at", (old, new, moved_at))
            conn.execute("DELETE FROM moved_paths WHERE old IN (SELECT old FROM moved_paths ORDER BY moved_at DESC "
                         "OFFSET %s)", (MOVED_KEEP,))
        return changed

    def moved_to(self, old: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute("SELECT new FROM moved_paths WHERE old=%s", (old,)).fetchone()
        return row[0] if row else None

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        """Running jobs whose worker stopped heartbeating: re-queue, or fail once attempts are used up."""
        params = {"stale": float(stale_s), "max": int(max_attempts)}
        with self._conn() as conn, conn.transaction():
            requeued = [r[0] for r in conn.execute(JOB_REAP_REQUEUE_SQL, params).fetchall()]
            failed = [r[0] for r in conn.execute(REAP_FAIL_SQL, params).fetchall()]
        return requeued, failed

    # ------------------------------------------------------------------ worker side
    def claim(self, pod: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(JOB_CLAIM_SQL, {"pod": pod}).fetchone()
        return row[0] if row else None

    def heartbeat(self, job_id: str, pod: str, progress: float, live: dict[str, Any] | None = None) -> bool:
        """False when the row is gone or no longer ours (deleted = cancel, or reaped). `live` (cycle 28) holds the
        optional stage/stage_started/frames_done/frames_total of the worker's progress line; absent or None keys
        are not written (an old worker publishes progress only)."""
        live = live or {}
        params = {"id": job_id, "pod": pod, "p": float(progress), **{k: live.get(k) for k in LIVE_KEYS}}
        with self._conn() as conn:
            return conn.execute(HEARTBEAT_SQL, params).rowcount == 1

    def history(self, model: str, extended: bool, limit: int = HISTORY_FETCH) -> list[dict[str, Any]]:
        """Newest complete jobs of the same model/extended that stored `timings`, as {status, finished, created, timings}
        (the eta_hint median applies the finer key and keeps the last HISTORY_LIMIT)."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT jsonb_build_object('status', doc->'status', 'finished', doc->'finished', 'created', doc->'created', "
                "'timings', doc->'timings') FROM jobs WHERE status='complete' AND doc->>'model'=%s "
                "AND doc->'extended' = to_jsonb(%s::boolean) AND jsonb_typeof(doc->'timings')='object' "
                "ORDER BY (doc->>'finished')::float8 DESC NULLS LAST, id DESC LIMIT %s",
                (model, bool(extended), int(limit))).fetchall()
        return [r[0] for r in rows]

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
                "doc = (doc - ARRAY['stage','stage_started','frames_done','frames_total','attempt']) "
                "|| '{\"status\":\"queued\",\"progress\":0.0}'::jsonb "
                "WHERE id=%s AND worker=%s AND status='running'", (job_id, pod)).rowcount == 1

    # ------------------------------------------------------------------ reports (cycle 20 W6)
    # Report docs follow docs/design/cycle20-w6-report-api.md 3.3; the table columns mirror `jobs`.
    def templates(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [r[0] for r in conn.execute("SELECT doc FROM report_templates ORDER BY lower(name), id").fetchall()]

    def save_template(self, item: dict[str, Any], max_templates: int, insert: bool) -> str | None:
        """Insert or update a template item. Returns None, or the refusal: 'exists', 'full' or 'missing'."""
        with self._conn() as conn, conn.transaction():
            conn.execute("LOCK TABLE report_templates IN SHARE ROW EXCLUSIVE MODE")
            clash = conn.execute("SELECT 1 FROM report_templates WHERE lower(name)=lower(%s) AND id<>%s",
                                 (item["name"], item["id"])).fetchone()
            if clash:
                return "exists"
            if insert:
                if conn.execute("SELECT count(*) FROM report_templates").fetchone()[0] >= max_templates:
                    return "full"
                conn.execute("INSERT INTO report_templates (id, name, doc, created, updated) VALUES (%s,%s,%s,%s,%s)",
                             (item["id"], item["name"], Jsonb(item), item["created"], item["updated"]))
                return None
            row = conn.execute("UPDATE report_templates SET name=%s, doc=%s, updated=%s WHERE id=%s RETURNING id",
                               (item["name"], Jsonb(item), item["updated"], item["id"])).fetchone()
            return None if row else "missing"

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT doc FROM report_templates WHERE id=%s", (template_id,)).fetchone()
        return row[0] if row else None

    def delete_template(self, template_id: str) -> bool:
        with self._conn() as conn:
            return conn.execute("DELETE FROM report_templates WHERE id=%s", (template_id,)).rowcount == 1

    def insert_report(self, doc: dict[str, Any], max_active: int) -> bool:
        """False when `max_active` reports are already queued or running."""
        with self._conn() as conn, conn.transaction():
            conn.execute("LOCK TABLE reports IN SHARE ROW EXCLUSIVE MODE")
            if conn.execute("SELECT count(*) FROM reports WHERE status IN ('queued','running')").fetchone()[0] \
                    >= max_active:
                return False
            conn.execute("INSERT INTO reports (id, status, created, doc) VALUES (%s, %s, %s, %s)",
                         (doc["id"], doc["status"], doc["created"], Jsonb(_clean(doc))))
        return True

    def list_reports(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [r[0] for r in conn.execute("SELECT doc FROM reports ORDER BY created DESC, id DESC").fetchall()]

    def get_report(self, report_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT doc FROM reports WHERE id=%s", (report_id,)).fetchone()
        return row[0] if row else None

    def set_report_pinned(self, report_id: str, pinned: bool) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("UPDATE reports SET doc=jsonb_set(doc,'{pinned}',to_jsonb(%s::boolean)) WHERE id=%s "
                               "RETURNING doc", (pinned, report_id)).fetchone()
        return row[0] if row else None

    def delete_report(self, report_id: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute("DELETE FROM reports WHERE id=%s RETURNING status", (report_id,)).fetchone()
        return row[0] if row else None

    def claim_report(self, pod: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(CLAIM_SQL.replace("jobs", "reports").replace(
                "'progress',0.0)", "'progress',0.0,'phase','')"), {"pod": pod}).fetchone()
        return row[0] if row else None

    def heartbeat_report(self, report_id: str, pod: str, progress: float, phase: str) -> bool:
        with self._conn() as conn:
            return conn.execute(
                "UPDATE reports SET heartbeat_at=now(), doc = doc || jsonb_build_object('progress', %(p)s::float8, "
                "'phase', %(ph)s::text) WHERE id=%(id)s AND worker=%(pod)s AND status='running'",
                {"id": report_id, "pod": pod, "p": float(progress), "ph": phase}).rowcount == 1

    def save_report_from_worker(self, doc: dict[str, Any], pod: str) -> bool:
        """Final state; `pinned` is kept from the row (a pin while the report ran survives)."""
        with self._conn() as conn:
            return conn.execute(
                "UPDATE reports SET status=%(s)s, doc = %(d)s || jsonb_build_object('pinned', "
                "coalesce(reports.doc->'pinned','false'::jsonb)) WHERE id=%(id)s AND worker=%(pod)s",
                {"s": doc["status"], "d": Jsonb(_clean(doc)), "id": doc["id"], "pod": pod}).rowcount == 1

    def reap_reports(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        params = {"stale": float(stale_s), "max": int(max_attempts)}
        requeue = REAP_REQUEUE_SQL.replace("jobs", "reports")
        fail = REAP_FAIL_SQL.replace("jobs", "reports").replace("the comparison worker", "the report worker")
        with self._conn() as conn, conn.transaction():
            requeued = [r[0] for r in conn.execute(requeue, params).fetchall()]
            failed = [r[0] for r in conn.execute(fail, params).fetchall()]
        return requeued, failed

    def last_pruned(self) -> float:
        with self._conn() as conn:
            row = conn.execute("SELECT v FROM report_state WHERE k='last_pruned'").fetchone()
        return float(row[0]) if row else 0.0

    def mark_pruned(self, when: float) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO report_state VALUES ('last_pruned', %s) ON CONFLICT (k) DO UPDATE SET v=excluded.v",
                         (when,))
