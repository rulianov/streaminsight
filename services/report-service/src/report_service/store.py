"""PostgreSQL store of report-service (database `report`, design 4.3): the monolith `streamscope.reporting.store.ReportStore` interface
(documents with revisions, runs with the schedule claim, source history, meta) on PostgreSQL, plus the leader lease.

Differences from the SQLite original:
* the schedule claim is a partial UNIQUE index on (definition_id, period_start) WHERE trigger = 'schedule' and `INSERT ... ON CONFLICT DO
  NOTHING`, so two replicas (or a leader change) can never insert the same scheduled run twice;
* runs carry `owner` (pod) and `updated`; interrupted runs are failed by the leader's housekeeping when not updated for `stale_run_s`
  (the monolith fails them at its own start: here another replica may still be working on them);
* the leader lease is a row (holder, until in database time); no Kubernetes RBAC is needed.
"""
from __future__ import annotations

import json
import secrets
import time
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

import psycopg
from psycopg.rows import dict_row
from streamscope.reporting.store import ConflictError

SCHEMA_VERSION = 1
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS definitions (id text PRIMARY KEY, data text NOT NULL, revision text NOT NULL, created float8 NOT NULL, updated float8 NOT NULL);
CREATE TABLE IF NOT EXISTS sets (id text PRIMARY KEY, data text NOT NULL, revision text NOT NULL, created float8 NOT NULL, updated float8 NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance (id text PRIMARY KEY, data text NOT NULL, revision text NOT NULL, created float8 NOT NULL, updated float8 NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
  id text PRIMARY KEY, definition_id text NOT NULL DEFAULT '', name text NOT NULL DEFAULT '', trigger text NOT NULL,
  period_start float8 NOT NULL, period_end float8 NOT NULL, zone text NOT NULL DEFAULT 'UTC', status text NOT NULL,
  created float8 NOT NULL, finished float8, data text NOT NULL DEFAULT '{}', owner text NOT NULL DEFAULT '', updated float8 NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS runs_schedule_claim ON runs (definition_id, period_start) WHERE trigger = 'schedule';
CREATE INDEX IF NOT EXISTS runs_definition ON runs (definition_id, trigger, period_start);
CREATE INDEX IF NOT EXISTS runs_created ON runs (created);
CREATE TABLE IF NOT EXISTS source_history (
  seq bigserial PRIMARY KEY, ts float8 NOT NULL, stream_id text COLLATE "C" NOT NULL, name text NOT NULL DEFAULT '',
  enabled boolean NOT NULL DEFAULT true, removed boolean NOT NULL DEFAULT false, protocol text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS source_history_stream ON source_history (stream_id, ts);
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS leader (id int PRIMARY KEY CHECK (id = 1), holder text NOT NULL DEFAULT '', until float8 NOT NULL DEFAULT 0, epoch bigint NOT NULL DEFAULT 0);
INSERT INTO leader (id) VALUES (1) ON CONFLICT DO NOTHING;
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""
DOC_TABLES = {"definitions": "definitions", "sets": "sets", "maintenance": "maintenance"}
ACTIVE = ("queued", "running", "sending")


class PgReportStore:
    def __init__(self, url: str, schema: str = "report", pool_max: int = 5, pool_timeout_s: float = 5.0, owner: str = "",
                 app_name: str = "report-service", clock: Any = time.time) -> None:
        self.url, self.schema, self.owner, self.clock = url, schema, owner, clock
        self.pool = None
        if pool_max > 0:
            from psycopg_pool import ConnectionPool
            self.pool = ConnectionPool(url, min_size=1, max_size=pool_max, timeout=pool_timeout_s, max_idle=30, name=app_name, open=False,
                                       check=ConnectionPool.check_connection,
                                       kwargs={"autocommit": True, "connect_timeout": 5, "application_name": app_name,
                                               "options": f"-c search_path={schema}", "keepalives": 1, "keepalives_idle": 30})
            self.pool.open(wait=False)

    # ------------------------------------------------------------------ connections
    @contextmanager
    def conn(self) -> Iterator[psycopg.Connection]:
        if self.pool is not None:
            with self.pool.connection() as c:
                yield c
            return
        c = psycopg.connect(self.url, autocommit=True, connect_timeout=5, options=f"-c search_path={self.schema}")
        try:
            yield c
        finally:
            c.close()

    def close(self) -> None:
        if self.pool is not None:
            self.pool.close(timeout=5)

    def migrate(self) -> int:
        with self.conn() as c:
            if self.schema != "public":
                c.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            with c.transaction():
                c.execute(f"SELECT pg_advisory_xact_lock(hashtext('report-service-migrate-{self.schema}'))")
                c.execute(SCHEMA_SQL)
            return int(c.execute("SELECT max(v) FROM schema_version").fetchone()[0])

    def drop_schema(self) -> None:
        if self.schema == "public":
            raise ValueError("refusing to drop public")
        with self.conn() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    def ping(self) -> None:
        with self.conn() as c:
            c.execute("SELECT 1 FROM leader LIMIT 1")

    # ------------------------------------------------------------------ meta
    def meta(self, key: str, default: str | None = None) -> str | None:
        with self.conn() as c:
            row = c.execute("SELECT value FROM meta WHERE key = %s", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, values: dict[str, Any]) -> None:
        with self.conn() as c, c.cursor() as cur:
            cur.executemany("INSERT INTO meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                            [(k, str(v)) for k, v in values.items()])

    # ------------------------------------------------------------------ leader lease
    def try_lead(self, holder: str, ttl_s: float) -> tuple[bool, int]:
        """Take or renew the lease (database time). -> (leader, epoch). The epoch grows on every change of holder."""
        with self.conn() as c:
            row = c.execute("UPDATE leader SET epoch = epoch + (CASE WHEN holder = %s THEN 0 ELSE 1 END), holder = %s, "
                            "until = extract(epoch FROM clock_timestamp()) + %s "
                            "WHERE id = 1 AND (holder = %s OR holder = '' OR until < extract(epoch FROM clock_timestamp())) RETURNING epoch",
                            (holder, holder, ttl_s, holder)).fetchone()
            if row:
                return True, int(row[0])
            return False, int(c.execute("SELECT epoch FROM leader WHERE id = 1").fetchone()[0])

    def release_lead(self, holder: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE leader SET until = 0 WHERE id = 1 AND holder = %s", (holder,))

    def leader_info(self) -> dict[str, Any]:
        with self.conn() as c:
            row = c.execute("SELECT holder, until, epoch, extract(epoch FROM clock_timestamp()) FROM leader WHERE id = 1").fetchone()
        return {"holder": row[0] if row[1] > row[3] else "", "until": row[1], "epoch": row[2]}

    # ------------------------------------------------------------------ source history (forward only)
    def append_history(self, rows: Iterable[tuple[float, str, str, bool, bool, str]]) -> None:
        rows = list(rows)
        if not rows:
            return
        with self.conn() as c, c.cursor() as cur:
            cur.executemany("INSERT INTO source_history (ts, stream_id, name, enabled, removed, protocol) VALUES (%s, %s, %s, %s, %s, %s)",
                            [(t, s, n, bool(e), bool(r), p) for t, s, n, e, r, p in rows])

    @staticmethod
    def _hist(r: dict[str, Any]) -> dict[str, Any]:
        return {"ts": r["ts"], "stream_id": r["stream_id"], "name": r["name"], "enabled": int(r["enabled"]), "removed": int(r["removed"]),
                "protocol": r["protocol"]}

    def latest_history(self) -> dict[str, dict[str, Any]]:
        with self.conn() as c:
            rows = c.cursor(row_factory=dict_row).execute(
                "SELECT DISTINCT ON (stream_id) * FROM source_history ORDER BY stream_id, seq DESC").fetchall()
        return {r["stream_id"]: self._hist(r) for r in rows}

    def history(self, until: float) -> dict[str, list[dict[str, Any]]]:
        with self.conn() as c:
            rows = c.cursor(row_factory=dict_row).execute("SELECT * FROM source_history WHERE ts <= %s ORDER BY stream_id, ts, seq",
                                                          (until,)).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(r["stream_id"], []).append(self._hist(r))
        return out

    def first_interval(self) -> dict[str, float]:
        return {}          # aggregates live in metrics-service (GET /v1/reports/status gives data_from)

    # ------------------------------------------------------------------ documents
    def docs(self, kind: str) -> list[dict[str, Any]]:
        table = DOC_TABLES[kind]
        with self.conn() as c:
            rows = c.execute(f"SELECT data, revision, created, updated FROM {table} ORDER BY created, id").fetchall()
        return [{**json.loads(r[0]), "revision": r[1], "created": r[2], "updated": r[3]} for r in rows]

    def doc(self, kind: str, doc_id: str) -> dict[str, Any] | None:
        table = DOC_TABLES[kind]
        with self.conn() as c:
            r = c.execute(f"SELECT data, revision, created, updated FROM {table} WHERE id = %s", (doc_id,)).fetchone()
        return {**json.loads(r[0]), "revision": r[1], "created": r[2], "updated": r[3]} if r else None

    def save_doc(self, kind: str, doc: dict[str, Any], revision: str | None, limit: int) -> dict[str, Any]:
        """Create or update; `revision` must match the stored one on update (optimistic concurrency, row lock)."""
        table = DOC_TABLES[kind]
        now = self.clock()
        body = {k: v for k, v in doc.items() if k not in ("revision", "created", "updated")}
        new_rev = secrets.token_hex(6)
        with self.conn() as c, c.transaction():
            c.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")          # serialises creates against the count limit
            row = c.execute(f"SELECT revision, created FROM {table} WHERE id = %s", (body["id"],)).fetchone()
            if row is None:
                if c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] >= limit:
                    raise ValueError(f"at most {limit} {kind} can be stored")
                created = now
            else:
                if revision is not None and revision != row[0]:
                    raise ConflictError(f"this {kind[:-1] if kind != 'maintenance' else 'window'} was changed elsewhere; reload it")
                created = row[1]
            c.execute(f"INSERT INTO {table} (id, data, revision, created, updated) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET "
                      "data = excluded.data, revision = excluded.revision, updated = excluded.updated",
                      (body["id"], json.dumps(body, separators=(",", ":")), new_rev, created, now))
        return {**body, "revision": new_rev, "created": created, "updated": now}

    def delete_doc(self, kind: str, doc_id: str) -> bool:
        with self.conn() as c:
            return c.execute(f"DELETE FROM {DOC_TABLES[kind]} WHERE id = %s", (doc_id,)).rowcount > 0

    # ------------------------------------------------------------------ runs
    def add_run(self, run: dict[str, Any]) -> bool:
        """Insert a run; False when a scheduled run for the same definition and period exists (the claim)."""
        with self.conn() as c:
            n = c.execute("INSERT INTO runs (id, definition_id, name, trigger, period_start, period_end, zone, status, created, finished, data, owner, updated) "
                          "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                          (run["id"], run["definition_id"], run["name"], run["trigger"], run["period_start"], run["period_end"], run["zone"],
                           run["status"], run["created"], run.get("finished"), json.dumps(run.get("data") or {}, separators=(",", ":")),
                           self.owner, self.clock())).rowcount
        return n == 1

    def update_run(self, run_id: str, status: str | None = None, finished: float | None = None, data: dict[str, Any] | None = None) -> None:
        with self.conn() as c, c.transaction():
            row = c.execute("SELECT data FROM runs WHERE id = %s FOR UPDATE", (run_id,)).fetchone()
            if row is None:
                return
            merged = {**json.loads(row[0]), **(data or {})}
            c.execute("UPDATE runs SET status = COALESCE(%s, status), finished = COALESCE(%s, finished), data = %s, updated = %s WHERE id = %s",
                      (status, finished, json.dumps(merged, separators=(",", ":"), default=str), self.clock(), run_id))

    @staticmethod
    def _run_row(r: dict[str, Any]) -> dict[str, Any]:
        d = {k: v for k, v in r.items() if k not in ("owner", "updated")}
        d.update(json.loads(d.pop("data") or "{}"))
        return d

    def runs(self, limit: int = 50, definition_id: str | None = None) -> list[dict[str, Any]]:
        with self.conn() as c:
            cur = c.cursor(row_factory=dict_row)
            if definition_id:
                rows = cur.execute("SELECT * FROM runs WHERE definition_id = %s ORDER BY created DESC LIMIT %s", (definition_id, limit)).fetchall()
            else:
                rows = cur.execute("SELECT * FROM runs ORDER BY created DESC LIMIT %s", (limit,)).fetchall()
        return [self._run_row(r) for r in rows]

    def run(self, run_id: str) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.cursor(row_factory=dict_row).execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()
        return self._run_row(r) if r else None

    def scheduled_periods(self, definition_id: str, since: float) -> set[float]:
        with self.conn() as c:
            return {r[0] for r in c.execute("SELECT period_start FROM runs WHERE definition_id = %s AND trigger = 'schedule' AND period_start >= %s",
                                            (definition_id, since)).fetchall()}

    def fail_interrupted_runs(self) -> None:
        """Monolith hook at start: a no-op here (other replicas may be running them); see fail_stale_runs."""

    def fail_stale_runs(self, older_than_s: float) -> int:
        cutoff = self.clock() - older_than_s
        with self.conn() as c:
            return c.execute("UPDATE runs SET status = 'failed', finished = %s, updated = %s, data = (data::jsonb || jsonb_build_object('error', "
                             "'the replica stopped before the run finished'))::text WHERE status = ANY(%s) AND updated < %s",
                             (self.clock(), self.clock(), list(ACTIVE), cutoff)).rowcount

    # ------------------------------------------------------------------ retention
    def prune(self, cutoff: float, run_cutoff: float, batch: int = 5000) -> dict[str, int]:
        """Runs older than `run_cutoff`; source history older than `cutoff` except each input's latest row."""
        out = {}
        with self.conn() as c:
            for table, where, arg in (("runs", "created < %s", run_cutoff),
                                      ("source_history", "ts < %s AND seq NOT IN (SELECT max(seq) FROM source_history GROUP BY stream_id)", cutoff)):
                total = 0
                while True:
                    n = c.execute(f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table} WHERE {where} LIMIT %s)", (arg, batch)).rowcount
                    total += n
                    if n < batch:
                        break
                out[table] = total
        return out

    def old_run_ids(self, run_cutoff: float) -> list[str]:
        with self.conn() as c:
            return [r[0] for r in c.execute("SELECT id FROM runs WHERE created < %s", (run_cutoff,)).fetchall()]
