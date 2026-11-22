"""PostgreSQL access (psycopg 3): capture_meta, tus upload sessions, legacy sync state.

Connections are autocommit and pooled by hand (LIFO, at most `POOL_MAX` idle ones): the hot path is GET /api/files, which
reads all of capture_meta once per call, and a TLS connect per request would dominate its latency. Broken connections are
dropped, never reused. Timestamps used for leases and expiry come from the database clock (`now()`), so replicas on
different clocks agree.
"""
from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA_VERSION = 2
POOL_MAX = 8
IDLE_MAX_S = 20.0          # an idle connection older than this is replaced (PostgreSQL or a proxy may have dropped it)
META_COLUMNS = ("path", "title", "reference", "description", "source", "created", "updated")
# Schema v2 (cycle 20 W1c): the monolith's Store.MEDIA_META_COLUMNS, same names, order and defaults (JSON columns as jsonb).
MEDIA_COLUMNS = ("role", "tags", "settings", "raw", "origin", "sha256", "sha256_size", "sha256_mtime")
MEDIA_JSON = {"tags": [], "settings": [], "raw": {}, "origin": {}}
MEDIA_FIELDS = ("title", "reference", "description", "source", *MEDIA_COLUMNS)    # = Store.MEDIA_META_FIELDS
ALL_META_COLUMNS = (*META_COLUMNS, *MEDIA_COLUMNS)                                 # SELECT * order of the SQLite table
META_SELECT = ",".join(ALL_META_COLUMNS)
FINAL_STATUSES = ("complete", "failed", "terminated")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS capture_meta (
  path        text PRIMARY KEY,
  title       text NOT NULL DEFAULT '', reference text NOT NULL DEFAULT '',
  description text NOT NULL DEFAULT '', source    text NOT NULL DEFAULT '',
  created     double precision NOT NULL, updated double precision NOT NULL
);
CREATE TABLE IF NOT EXISTS uploads (
  id          uuid PRIMARY KEY,
  filename    text NOT NULL,
  length      bigint NOT NULL CHECK (length > 0),
  "offset"    bigint NOT NULL DEFAULT 0,
  meta        jsonb NOT NULL,
  status      text NOT NULL CHECK (status IN ('receiving','stored','complete','failed','terminated')),
  target      text, result jsonb, error text,
  lease_owner text, lease_until timestamptz,
  created     timestamptz NOT NULL DEFAULT now(), updated timestamptz NOT NULL DEFAULT now(),
  expires     timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS uploads_status_expires ON uploads (status, expires);
CREATE TABLE IF NOT EXISTS legacy_sync (id int PRIMARY KEY CHECK (id = 1), last_run double precision, last_ok double precision, rows int);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""

# Schema v2 (cycle 20 W1c, expand only): the extended media metadata and the tus target. 1.1.0 names its columns, so a
# rollback keeps working and the new values stay in the table.
SCHEMA_V2_SQL = """
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS role text NOT NULL DEFAULT '';
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS tags jsonb NOT NULL DEFAULT '[]';
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS settings jsonb NOT NULL DEFAULT '[]';
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS raw jsonb NOT NULL DEFAULT '{}';
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS origin jsonb NOT NULL DEFAULT '{}';
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS sha256 text NOT NULL DEFAULT '';
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS sha256_size bigint NOT NULL DEFAULT 0;
ALTER TABLE capture_meta ADD COLUMN IF NOT EXISTS sha256_mtime double precision NOT NULL DEFAULT 0;
ALTER TABLE uploads ADD COLUMN IF NOT EXISTS target_id text NOT NULL DEFAULT 'uploads';
CREATE INDEX IF NOT EXISTS uploads_target_status ON uploads (target_id, status);
INSERT INTO schema_version VALUES (2) ON CONFLICT DO NOTHING;
"""

# Legacy store.py:490-495, with %s placeholders.
SET_META_SQL = (
    "INSERT INTO capture_meta(path,title,reference,description,source,created,updated) "
    "VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(path) DO UPDATE SET title=excluded.title, "
    "reference=excluded.reference, description=excluded.description, updated=excluded.updated, "
    "source=CASE WHEN excluded.source='' THEN capture_meta.source ELSE excluded.source END"
)

# Importer rule (design 2.4): newer wins, an empty source keeps the old one, created keeps the earliest.
IMPORT_META_SQL = """
INSERT INTO capture_meta(path,title,reference,description,source,created,updated)
VALUES (%(path)s,%(title)s,%(reference)s,%(description)s,%(source)s,%(created)s,%(updated)s)
ON CONFLICT (path) DO UPDATE SET title=EXCLUDED.title, reference=EXCLUDED.reference, description=EXCLUDED.description,
  source = CASE WHEN EXCLUDED.source='' THEN capture_meta.source ELSE EXCLUDED.source END,
  created = LEAST(capture_meta.created, EXCLUDED.created), updated = EXCLUDED.updated
WHERE EXCLUDED.updated > capture_meta.updated
"""

IMPORT_META_V2_SQL = """
INSERT INTO capture_meta(path,title,reference,description,source,created,updated,role,tags,settings,raw,origin,sha256,sha256_size,
                         sha256_mtime)
VALUES (%(path)s,%(title)s,%(reference)s,%(description)s,%(source)s,%(created)s,%(updated)s,%(role)s,%(tags)s,%(settings)s,%(raw)s,
        %(origin)s,%(sha256)s,%(sha256_size)s,%(sha256_mtime)s)
ON CONFLICT (path) DO UPDATE SET title=EXCLUDED.title, reference=EXCLUDED.reference, description=EXCLUDED.description,
  source = CASE WHEN EXCLUDED.source='' THEN capture_meta.source ELSE EXCLUDED.source END,
  created = LEAST(capture_meta.created, EXCLUDED.created), updated = EXCLUDED.updated,
  role=EXCLUDED.role, tags=EXCLUDED.tags, settings=EXCLUDED.settings, raw=EXCLUDED.raw, origin=EXCLUDED.origin,
  sha256=EXCLUDED.sha256, sha256_size=EXCLUDED.sha256_size, sha256_mtime=EXCLUDED.sha256_mtime
WHERE EXCLUDED.updated > capture_meta.updated
"""

UPLOAD_COLUMNS = ('id::text AS id, filename, length, "offset", meta, status, target, target_id, result, error, lease_owner, '
                  'lease_until, created, updated, expires, expires < now() AS expired')


def meta_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Store._meta_row of the monolith: the JSON columns as their type, a damaged value as the empty default."""
    if row is None:
        return None
    item = dict(row)
    for key, default in MEDIA_JSON.items():
        if key in item and not isinstance(item[key], type(default)):
            item[key] = type(default)()
    return item


def json_values(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: Jsonb(v) if k in MEDIA_JSON else v for k, v in fields.items()}


def clean_imported(row: dict[str, Any]) -> dict[str, Any]:
    """The extended columns of a legacy row, each coerced to its column type (a damaged value becomes the default)."""
    out: dict[str, Any] = {}
    for key, default in MEDIA_JSON.items():
        out[key] = row.get(key) if isinstance(row.get(key), type(default)) else type(default)()
    out["role"] = row.get("role") if isinstance(row.get("role"), str) else ""
    out["sha256"] = row.get("sha256") if isinstance(row.get("sha256"), str) else ""
    try:
        out["sha256_size"] = int(row.get("sha256_size") or 0)
        out["sha256_mtime"] = float(row.get("sha256_mtime") or 0)
    except (TypeError, ValueError):
        out["sha256_size"], out["sha256_mtime"] = 0, 0.0
    return out


class PgStore:
    def __init__(self, url: str, schema: str = "public", connect_timeout: int = 5) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid schema {schema!r}")
        self.url, self.schema, self.connect_timeout = url, schema, connect_timeout
        self._idle: list[tuple[psycopg.Connection, float]] = []
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ connections
    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.url, connect_timeout=self.connect_timeout, autocommit=True,
                               options=f"-c search_path={self.schema}", row_factory=dict_row)

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        conn = None
        with self._lock:
            while self._idle:
                candidate, since = self._idle.pop()
                if not candidate.closed and not candidate.broken and time.monotonic() - since < IDLE_MAX_S:
                    conn = candidate
                    break
                try:
                    candidate.close()
                except Exception:
                    pass
        if conn is None:
            conn = self._connect()
        failed = True
        try:
            yield conn
            failed = False
        finally:
            healthy = (not failed and not conn.closed and not conn.broken
                       and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE)
            if healthy:
                with self._lock:
                    if len(self._idle) < POOL_MAX:
                        self._idle.append((conn, time.monotonic()))
                        conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn, _ in idle:
            try:
                conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ schema / health
    def migrate(self) -> int:
        """Idempotent, expand-only. Safe to run concurrently (advisory lock)."""
        conn = self._connect()
        try:
            if self.schema != "public":
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            conn.execute("SELECT pg_advisory_lock(727105)")
            try:
                conn.execute(SCHEMA_SQL)
                conn.execute(SCHEMA_V2_SQL)
            finally:
                conn.execute("SELECT pg_advisory_unlock(727105)")
            return conn.execute("SELECT max(v) AS v FROM schema_version").fetchone()["v"]
        finally:
            conn.close()

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1 FROM capture_meta LIMIT 1")

    @contextmanager
    def advisory(self, name: str) -> Iterator[bool]:
        """Session advisory lock on a dedicated connection: yields False when another replica holds it."""
        conn = self._connect()
        try:
            got = conn.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS ok", (name,)).fetchone()["ok"]
            try:
                yield bool(got)
            finally:
                if got:
                    conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (name,))
        finally:
            conn.close()

    # ------------------------------------------------------------------ capture_meta (the manager.store interface)
    def capture_meta(self) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {META_SELECT} FROM capture_meta").fetchall()
        return {row["path"]: meta_row(row) for row in rows}

    def get_meta(self, path: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            return meta_row(conn.execute(f"SELECT {META_SELECT} FROM capture_meta WHERE path=%s", (path,)).fetchone())

    def set_capture_meta(self, path: str, title: str, reference: str, description: str,
                         source: str | None = None) -> dict[str, Any]:
        now = time.time()
        with self._conn() as conn:
            conn.execute(SET_META_SQL, (path, title, reference, description, source or "", now, now))
        return self.get_meta(path)

    # ---- cycle 20 W1c: the monolith's Store.media_meta / update_media_meta / bulk_media_meta on PostgreSQL
    def media_meta(self, path: str) -> dict[str, Any] | None:
        return self.get_meta(path)

    def update_media_meta(self, path: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Partial upsert: only the given columns change (fields must be cleaned by the caller)."""
        unknown = set(fields) - set(MEDIA_FIELDS)
        if unknown:
            raise ValueError(f"unknown metadata field {sorted(unknown)[0]}")
        values = json_values(fields)
        now = time.time()
        columns = ["path", *values, "created", "updated"]
        update = ", ".join([*(f"{key}=EXCLUDED.{key}" for key in values), "updated=EXCLUDED.updated"])
        with self._conn() as conn:
            row = conn.execute(
                f"INSERT INTO capture_meta({','.join(columns)}) VALUES({','.join(['%s'] * len(columns))}) "
                f"ON CONFLICT (path) DO UPDATE SET {update} RETURNING {META_SELECT}",
                (path, *values.values(), now, now)).fetchone()
        return meta_row(row)

    def bulk_media_meta(self, paths: list[str], set_fields: dict[str, Any] | None = None,
                        tags_add: list[str] | None = None, tags_remove: list[str] | None = None, max_tags: int = 16) -> int:
        """Same change on many files in one transaction; tags compare case-insensitively. Returns the number of paths."""
        set_fields = dict(set_fields or {})
        if set(set_fields) - {"role"}:
            raise ValueError("only role can be set in bulk")
        removed = {tag.casefold() for tag in tags_remove or []}
        unique = list(dict.fromkeys(paths))
        now = time.time()
        with self._conn() as conn, conn.transaction():
            for path in unique:
                row = conn.execute("SELECT tags FROM capture_meta WHERE path=%s FOR UPDATE", (path,)).fetchone()
                tags = row["tags"] if row and isinstance(row["tags"], list) else []
                tags = [tag for tag in tags if isinstance(tag, str) and tag.casefold() not in removed]
                for tag in tags_add or []:
                    if tag.casefold() not in {t.casefold() for t in tags}:
                        tags.append(tag)
                if len(tags) > max_tags:
                    raise ValueError(f"at most {max_tags} tags")      # the transaction rolls back: all or nothing
                values = json_values({**set_fields, "tags": tags})
                columns = ["path", *values, "created", "updated"]
                update = ", ".join([*(f"{key}=EXCLUDED.{key}" for key in values), "updated=EXCLUDED.updated"])
                conn.execute(
                    f"INSERT INTO capture_meta({','.join(columns)}) VALUES({','.join(['%s'] * len(columns))}) "
                    f"ON CONFLICT (path) DO UPDATE SET {update}", (path, *values.values(), now, now))
        return len(unique)

    def delete_capture_meta(self, path: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM capture_meta WHERE path=%s", (path,))

    def import_meta(self, rows: list[dict[str, Any]]) -> int:
        """Upsert legacy rows with the importer rule. Returns how many rows were inserted or changed. Rows of legacy-core
        >= 0.16.0 carry the extended columns (feature: `role` in the row) and replace them too; older rows leave them as they are."""
        changed = 0
        with self._conn() as conn, conn.transaction():
            for row in rows:
                params = {k: row.get(k, "" if k not in ("created", "updated") else 0.0) for k in META_COLUMNS}
                params["source"] = params["source"] or ""
                if "role" in row:
                    params.update(json_values(clean_imported(row)))
                    changed += conn.execute(IMPORT_META_V2_SQL, params).rowcount
                else:
                    changed += conn.execute(IMPORT_META_SQL, params).rowcount
        return changed

    # ------------------------------------------------------------------ legacy sync state
    def record_sync(self, last_run: float, last_ok: float | None, rows: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO legacy_sync(id,last_run,last_ok,rows) VALUES (1,%(r)s,%(o)s,%(n)s) ON CONFLICT (id) DO UPDATE "
                "SET last_run=EXCLUDED.last_run, last_ok=COALESCE(EXCLUDED.last_ok, legacy_sync.last_ok), rows=EXCLUDED.rows",
                {"r": last_run, "o": last_ok, "n": rows})

    def sync_state(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            return conn.execute("SELECT last_run,last_ok,rows FROM legacy_sync WHERE id=1").fetchone()

    # ------------------------------------------------------------------ uploads (tus)
    def create_upload(self, upload_id: str, filename: str, length: int, meta: dict[str, Any], expiry_s: float,
                      target_id: str = "uploads") -> dict[str, Any]:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO uploads(id,filename,length,meta,status,expires,target_id) "
                "VALUES (%s,%s,%s,%s,'receiving', now()+make_interval(secs => %s),%s)",
                (upload_id, filename, length, Jsonb(meta), float(expiry_s), target_id))
        return self.get_upload(upload_id)

    def receiving(self, target_id: str, exclude: str | None = None, filename: str | None = None,
                  active_s: float | None = None) -> list[dict[str, Any]]:
        """Unexpired `receiving` rows of one tus target (quota / free-space reservation, name collision of parallel uploads)."""
        sql = ("SELECT id::text AS id, filename, length, meta FROM uploads WHERE status='receiving' AND target_id=%(t)s "
               "AND expires > now()")
        if exclude:
            sql += " AND id <> %(x)s::uuid"
        if filename is not None:
            sql += " AND filename = %(f)s"
        if active_s is not None:
            sql += " AND updated > now()-make_interval(secs => %(a)s)"
        with self._conn() as conn:
            return conn.execute(sql, {"t": target_id, "x": exclude, "f": filename,
                                      "a": float(active_s or 0)}).fetchall()

    def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            return conn.execute(f"SELECT {UPLOAD_COLUMNS} FROM uploads WHERE id=%s", (upload_id,)).fetchone()

    def lease(self, upload_id: str, token: str, lease_s: float) -> bool:
        """Take the PATCH lease. `token` is unique per request, so two requests of one pod exclude each other too."""
        with self._conn() as conn:
            return conn.execute(
                "UPDATE uploads SET lease_owner=%(t)s, lease_until=now()+make_interval(secs => %(s)s) "
                "WHERE id=%(id)s AND status='receiving' AND (lease_owner IS NULL OR lease_until<now() OR lease_owner=%(t)s)",
                {"id": upload_id, "t": token, "s": float(lease_s)}).rowcount == 1

    def renew_lease(self, upload_id: str, token: str, lease_s: float) -> bool:
        with self._conn() as conn:
            return conn.execute(
                "UPDATE uploads SET lease_until=now()+make_interval(secs => %(s)s) "
                "WHERE id=%(id)s AND lease_owner=%(t)s AND status='receiving'",
                {"id": upload_id, "t": token, "s": float(lease_s)}).rowcount == 1

    def release_lease(self, upload_id: str, token: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE uploads SET lease_owner=NULL, lease_until=NULL WHERE id=%s AND lease_owner=%s",
                         (upload_id, token))

    def commit_offset(self, upload_id: str, token: str, offset: int, expiry_s: float) -> bool:
        """Record the stored offset and release the lease; False when the lease was lost or the upload ended."""
        with self._conn() as conn:
            return conn.execute(
                'UPDATE uploads SET "offset"=%(o)s, updated=now(), expires=now()+make_interval(secs => %(e)s), '
                "lease_owner=NULL, lease_until=NULL WHERE id=%(id)s AND lease_owner=%(t)s AND status='receiving'",
                {"id": upload_id, "t": token, "o": int(offset), "e": float(expiry_s)}).rowcount == 1

    def set_stored(self, upload_id: str, target: str, offset: int) -> bool:
        """receiving -> stored (or a repeat on stored): the file is complete and about to be renamed."""
        with self._conn() as conn:
            return conn.execute(
                'UPDATE uploads SET status=\'stored\', target=%s, "offset"=%s, updated=now(), lease_owner=NULL, lease_until=NULL '
                "WHERE id=%s AND status IN ('receiving','stored')", (target, int(offset), upload_id)).rowcount == 1

    def set_complete(self, upload_id: str, result: dict[str, Any], error: str | None = None) -> bool:
        with self._conn() as conn:
            return conn.execute(
                "UPDATE uploads SET status='complete', result=%s, error=%s, updated=now() WHERE id=%s AND status='stored'",
                (Jsonb(result), error, upload_id)).rowcount == 1

    def set_failed(self, upload_id: str, error: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE uploads SET status='failed', error=%s, updated=now(), lease_owner=NULL, lease_until=NULL "
                         "WHERE id=%s AND status IN ('receiving','stored')", (error, upload_id))

    def terminate(self, upload_id: str, reason: str | None = None) -> bool:
        """receiving -> terminated. False when the upload had already ended in another state."""
        with self._conn() as conn:
            return conn.execute(
                "UPDATE uploads SET status='terminated', error=COALESCE(%s, error), updated=now(), lease_owner=NULL, "
                "lease_until=NULL WHERE id=%s AND status='receiving'", (reason, upload_id)).rowcount == 1

    # ---- janitor queries
    def expire_uploads(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "UPDATE uploads SET status='terminated', error='expired', updated=now(), lease_owner=NULL, lease_until=NULL "
                "WHERE status='receiving' AND expires<now() RETURNING id::text AS id").fetchall()
        return [r["id"] for r in rows]

    def stuck_uploads(self, stored_after_s: float) -> list[dict[str, Any]]:
        """Rows to finalise: `stored` for a while, or `receiving` without a live lease (the janitor checks the file size)."""
        with self._conn() as conn:
            return conn.execute(
                f"SELECT {UPLOAD_COLUMNS} FROM uploads WHERE "
                "(status='stored' AND updated < now()-make_interval(secs => %(s)s)) OR "
                "(status='receiving' AND (lease_owner IS NULL OR lease_until<now()) AND updated < now()-make_interval(secs => %(s)s))",
                {"s": float(stored_after_s)}).fetchall()

    def live_part_ids(self) -> set[str]:
        with self._conn() as conn:
            return {r["id"] for r in conn.execute("SELECT id::text AS id FROM uploads WHERE status IN ('receiving','stored')").fetchall()}

    def purge_uploads(self, older_than_s: float) -> int:
        with self._conn() as conn:
            return conn.execute(
                "DELETE FROM uploads WHERE status IN ('complete','failed','terminated') "
                "AND updated < now()-make_interval(secs => %s)", (float(older_than_s),)).rowcount
