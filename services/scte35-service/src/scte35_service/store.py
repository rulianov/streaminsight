"""PostgreSQL access (psycopg 3). Table `scte35` mirrors legacy's, plus derived columns for facets and /v1 (design section 2).
`PgStore` is also the adapter ApiHandler talks to: `scte35_list` and `scte35_facets` reproduce Store.scte35_list / scte35_facets
byte for byte (design 1.2): the SQL part runs in PostgreSQL, the post-filter loop and the Counter code are the legacy Python.

Writes (ingest, anti-entropy, purge, prune) use one short-lived connection per operation (autocommit; explicit transactions where several
statements must be atomic). The read paths of the API (`scte35_list`, `scte35_facets`, `/v1` events and facets) use a small pool of persistent
connections (1.0.2, finding F10): no TCP connect, authentication or `search_path` start-up per request, and psycopg prepares the statements
after five uses. A pooled connection that turns out to be broken is replaced once and the read retried; /readyz and every write keep using a
fresh connection, so database outages are detected exactly as before.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import psycopg
from streamscope.store import Store

from .brief_vendored import scte35_brief, scte35_direction
from .config import BLOCK
from .derive import INT64_MAX, INT64_MIN, Derived

SCHEMA_VERSION = 1
COLUMNS = "id, ts, stream_id, command, event_id, pts_time, data"          # legacy `SELECT *` order
LEGACY_KEYS = ("id", "ts", "stream_id", "command", "event_id", "pts_time", "data")
INGEST_KEY = "EVENTS"
POST_CANDIDATES = 50000
LIKE_PATTERN_MAX = 50000          # SQLite's SQLITE_MAX_LIKE_PATTERN_LENGTH: longer patterns raise OperationalError there
LOWER = "translate({}, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS scte35 (
  id           bigint PRIMARY KEY,
  ts           double precision NOT NULL,
  stream_id    text COLLATE "C" NOT NULL,
  command      text COLLATE "C" NOT NULL,
  event_id     bigint,
  pts_time     bigint,
  data         text NOT NULL,
  pid          integer,
  crc_ok       boolean,
  splice_immediate boolean,
  out_of_network   boolean,
  seg_labels   text[] COLLATE "C" NOT NULL DEFAULT '{{}}',
  derived_exact boolean NOT NULL,
  origin       text NOT NULL CHECK (origin IN ('legacy','analysis','probe')),
  kind         text NOT NULL CHECK (kind IN ('live','file')),
  analysis_id  bigint,
  path         text,
  event_uuid   uuid UNIQUE,
  src_seq      bigint NOT NULL,
  received_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE SEQUENCE IF NOT EXISTS scte35_native_id START {base};
CREATE INDEX IF NOT EXISTS scte35_ts         ON scte35 (ts DESC, id);
CREATE INDEX IF NOT EXISTS scte35_stream_ts  ON scte35 (stream_id, ts DESC, id);
CREATE INDEX IF NOT EXISTS scte35_command_ts ON scte35 (command, ts DESC, id);
CREATE INDEX IF NOT EXISTS scte35_legacy_id  ON scte35 (id) WHERE origin = 'legacy';
CREATE INDEX IF NOT EXISTS scte35_analysis   ON scte35 (analysis_id) WHERE analysis_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS ingest_state (stream text PRIMARY KEY, last_seq bigint NOT NULL, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS scte35_watch (stream_id text PRIMARY KEY, data text NOT NULL);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""

INSERT_COLUMNS = ("id, ts, stream_id, command, event_id, pts_time, data, pid, crc_ok, splice_immediate, out_of_network, "
                  "seg_labels, derived_exact, origin, kind, analysis_id, path, event_uuid, src_seq")
VALUES = ("%(ts)s, %(stream_id)s, %(command)s, %(event_id)s, %(pts_time)s, %(data)s, %(pid)s, %(crc_ok)s, %(splice_immediate)s, "
          "%(out_of_network)s, %(seg_labels)s::text[], %(derived_exact)s, %(origin)s, %(kind)s, %(analysis_id)s, %(path)s, "
          "%(event_uuid)s, %(seq)s")
UPSERT_LEGACY_SQL = f"""
INSERT INTO scte35 ({INSERT_COLUMNS})
VALUES (%(id)s, {VALUES})
ON CONFLICT (id) DO UPDATE SET ts=excluded.ts, stream_id=excluded.stream_id, command=excluded.command, event_id=excluded.event_id,
  pts_time=excluded.pts_time, data=excluded.data, pid=excluded.pid, crc_ok=excluded.crc_ok, splice_immediate=excluded.splice_immediate,
  out_of_network=excluded.out_of_network, seg_labels=excluded.seg_labels, derived_exact=excluded.derived_exact, kind=excluded.kind,
  event_uuid=excluded.event_uuid, src_seq=excluded.src_seq, received_at=clock_timestamp()
WHERE scte35.ts IS DISTINCT FROM excluded.ts
RETURNING id, (xmax = 0) AS inserted
"""
INSERT_NATIVE_SQL = f"""
INSERT INTO scte35 ({INSERT_COLUMNS})
VALUES (nextval('scte35_native_id'), {VALUES})
ON CONFLICT (event_uuid) DO NOTHING
RETURNING id
"""
SYNC_DELETE_SQL = """
DELETE FROM scte35 WHERE origin='legacy' AND id BETWEEN %(lo)s AND %(hi)s AND ts >= %(floor)s AND id <> ALL(%(keep)s::bigint[])
"""


@dataclass
class ApplyResult:
    inserted: int = 0
    replaced: int = 0
    noop: int = 0
    native_inserted: int = 0
    conflicting: list[dict[str, Any]] = field(default_factory=list)   # native duplicates whose stored row differs (F1)
    sync_upserted: int = 0
    sync_deleted: int = 0
    last_seq: int = 0


def row_params(row: dict[str, Any], derived: Derived) -> dict[str, Any]:
    return {**row, "pid": derived.pid, "crc_ok": derived.crc_ok, "splice_immediate": derived.splice_immediate,
            "out_of_network": derived.out_of_network, "seg_labels": derived.seg_labels, "derived_exact": derived.exact}


def _like_pattern(q: Any) -> str:
    escaped = str(q).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")      # verbatim Store.scte35_list
    return f"%{escaped}%"


class EncodeCache:
    """Memo of the JSON text of one list item, keyed by the COMPLETE database row (id, ts, stream_id, command, event_id, pts_time, data).

    The value is a pure function of the key (`json.dumps(item)` of the legacy item), so an entry can never be stale: a deleted, replaced or
    re-ingested row has a different key or is simply not returned by the query any more. No invalidation is needed. Bounded in bytes (LRU).
    """

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self.lock = threading.Lock()
        self.items: OrderedDict[tuple, bytes] = OrderedDict()
        self.size = 0
        self.hits = 0
        self.misses = 0

    @property
    def enabled(self) -> bool:
        return self.max_bytes > 0

    def get_many(self, keys: list[tuple]) -> list[bytes | None]:
        with self.lock:
            out = []
            for key in keys:
                value = self.items.get(key)
                if value is not None:
                    self.items.move_to_end(key)
                out.append(value)
            self.hits += sum(v is not None for v in out)
            self.misses += sum(v is None for v in out)
            return out

    def put_many(self, pairs: list[tuple[tuple, bytes]]) -> None:
        with self.lock:
            for key, value in pairs:
                if key in self.items:
                    continue
                self.items[key] = value
                self.size += len(value) + len(key[6])
            while self.size > self.max_bytes and self.items:
                key, value = self.items.popitem(last=False)
                self.size -= len(value) + len(key[6])


class PgStore:
    def __init__(self, url: str, schema: str = "public", id_base: int = 1_000_000_000, connect_timeout: int = 5,
                 pool_size: int = 4, pool_max_idle_s: float = 120.0, encode_cache_mb: float = 16.0) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid schema {schema!r}")
        self.url, self.schema, self.id_base, self.connect_timeout = url, schema, int(id_base), connect_timeout
        self.pool_size, self.pool_max_idle_s = max(0, int(pool_size)), float(pool_max_idle_s)
        self._pool: list[tuple[psycopg.Connection, float]] = []
        self._pool_lock = threading.Lock()
        self.stats_counters = {"pool_connects": 0, "pool_reuses": 0, "pool_retries": 0}
        self.encode_cache = EncodeCache(int(encode_cache_mb * 1024 * 1024))

    def _connect(self, persistent: bool = False) -> psycopg.Connection:
        extra = {}
        if persistent:
            # a peer that vanished without a FIN (node loss, firewall) must not hang a request: fail within ~10 s, then the retry reconnects
            extra = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 5, "keepalives_count": 3, "tcp_user_timeout": 10000}
        return psycopg.connect(self.url, connect_timeout=self.connect_timeout, autocommit=True,
                               options=f"-c search_path={self.schema}", **extra)

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ pooled reads
    def _take(self) -> tuple[psycopg.Connection, bool]:
        """-> (connection, reused). Idle connections older than pool_max_idle_s are dropped (the server or a proxy may have closed them)."""
        now = time.monotonic()
        stale: list[psycopg.Connection] = []
        conn = None
        with self._pool_lock:
            while self._pool:
                candidate, since = self._pool.pop()                  # most recently used first
                if now - since > self.pool_max_idle_s or candidate.closed or candidate.broken:
                    stale.append(candidate)
                    continue
                conn = candidate
                break
        for old in stale:
            self._discard(old)
        if conn is not None:
            self.stats_counters["pool_reuses"] += 1
            return conn, True
        self.stats_counters["pool_connects"] += 1
        return self._connect(persistent=True), False

    @staticmethod
    def _discard(conn: psycopg.Connection) -> None:
        try:
            conn.close()
        except Exception:                                            # noqa: BLE001
            pass

    def _give_back(self, conn: psycopg.Connection) -> None:
        healthy = (not conn.closed and not conn.broken and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE)
        if healthy:
            with self._pool_lock:
                if len(self._pool) < self.pool_size:
                    self._pool.append((conn, time.monotonic()))
                    return
        self._discard(conn)

    def _read(self, fn: Any) -> Any:
        """Run fn(conn) on a pooled connection. If a REUSED connection is found broken, replace it once and run fn again (reads only)."""
        conn, reused = self._take()
        try:
            try:
                return fn(conn)
            except psycopg.Error:
                if not (reused and (conn.closed or conn.broken)):
                    raise
                self._discard(conn)
                self.stats_counters["pool_retries"] += 1
                conn = self._connect(persistent=True)
                return fn(conn)
        finally:
            self._give_back(conn)

    def close(self) -> None:
        with self._pool_lock:
            pool, self._pool = self._pool, []
        for conn, _ in pool:
            self._discard(conn)

    # ------------------------------------------------------------------ schema / health
    def migrate(self) -> int:
        """Idempotent, expand-only, safe to run concurrently."""
        with self._conn() as conn:
            if self.schema != "public":
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            conn.execute("SELECT pg_advisory_lock(727135)")
            try:
                conn.execute(SCHEMA_SQL.format(base=self.id_base))
                from .counts import SCHEMA_SQL as COUNTS_SQL
                conn.execute(COUNTS_SQL)                      # step 2 (cycle 22): scte35_counts_15m, expand only
            finally:
                conn.execute("SELECT pg_advisory_unlock(727135)")
            return conn.execute("SELECT max(v) FROM schema_version").fetchone()[0]

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1 FROM scte35 LIMIT 1")

    # ------------------------------------------------------------------ the legacy read API (ApiHandler branches call these)
    def scte35_list(self, f: dict[str, Any], limit: int = 2000, fields: str | None = None,
                    meta: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Store.scte35_list: the SQL part in PostgreSQL (design 1.2), then the verbatim Python loop; `fields="summary"` and the
        `truncated` flag in `meta` as in the monolith (cycle 23 U5, U7)."""
        query = self._list_query(f, limit)
        if query is None:
            if meta is not None:
                meta["truncated"] = False
            return []
        sql, params, post = query
        rows = self._read(lambda conn: conn.execute(sql, params).fetchall())
        result = self._post_filter(f, rows, limit)
        if meta is not None:
            meta["truncated"] = bool(post and len(rows) >= POST_CANDIDATES and len(result) < limit)
        return [scte35_brief(item) for item in result] if fields == "summary" else result

    def scte35_list_body(self, f: dict[str, Any], limit: int = 2000, fields: str | None = None,
                         meta: dict[str, Any] | None = None) -> bytes:
        """The exact bytes of `json.dumps(scte35_list(f, limit, fields), separators=(",", ":"), default=str).encode()`, built without
        parsing and re-encoding rows that were encoded before (EncodeCache). Post-filter and summary queries take the verbatim loop."""
        if meta is not None:
            meta["truncated"] = False
        query = self._list_query(f, limit)
        if query is None:
            return b"[]"
        sql, params, post = query
        rows = self._read(lambda conn: conn.execute(sql, params).fetchall())
        if post or fields == "summary" or not self.encode_cache.enabled:
            result = self._post_filter(f, rows, limit)
            if meta is not None:
                meta["truncated"] = bool(post and len(rows) >= POST_CANDIDATES and len(result) < limit)
            if fields == "summary":
                result = [scte35_brief(item) for item in result]
            return json.dumps(result, separators=(",", ":"), default=str).encode()
        return self._encode_rows(rows[:max(limit, 1)])

    def scte35_event(self, row_id: int) -> dict[str, Any] | None:
        """Store.scte35_event: one row in the legacy shape with `data` parsed (GET /api/scte35/<id>, cycle 23 U5)."""
        row = self._read(lambda conn: conn.execute(f"SELECT {COLUMNS} FROM scte35 WHERE id = %s", (row_id,)).fetchone())
        if row is None:
            return None
        item = dict(zip(LEGACY_KEYS, row))
        item["data"] = json.loads(item["data"])
        return item

    def _encode_rows(self, rows: list[tuple]) -> bytes:
        """Without post filters the baseline loop keeps every row (it stops after max(limit, 1) of them): item = the row as a dict with
        `data` parsed. Bad stored JSON raises exactly where the baseline loop raises (json.loads, then event.get)."""
        cache = self.encode_cache
        found = cache.get_many(rows)                      # a row tuple is hashable: (id, ts, stream_id, command, event_id, pts_time, data)
        fresh: list[tuple[tuple, bytes]] = []
        for i, row in enumerate(rows):
            if found[i] is None:
                item = dict(zip(LEGACY_KEYS, row))
                event = json.loads(item["data"])
                event.get("detail")                        # the baseline loop calls event.get("detail"): an AttributeError for a non-object
                item["data"] = event
                found[i] = json.dumps(item, separators=(",", ":"), default=str).encode()
                fresh.append((row, found[i]))
        if fresh:
            cache.put_many(fresh)
        return b"[" + b",".join(found) + b"]"

    def _list_query(self, f: dict[str, Any], limit: int) -> tuple[str, tuple, bool] | None:
        """The checks and the SQL of Store.scte35_list. -> (sql, params, post_mode), or None when the answer is the empty list."""
        since = f.get("since") or 0
        until = f.get("until") or time.time() + 60
        clauses, values = ["ts >= %s", "ts <= %s"], [since, until]
        for column in ("stream_id", "command", "event_id"):
            if f.get(column) not in (None, ""):
                clauses.append(f"{column} = %s")
                values.append(f[column])
        pattern = None
        if f.get("q"):
            pattern = _like_pattern(f["q"])
            length = len(pattern.encode("utf-8", "surrogatepass"))
            # SQLite's LIKE reads the pattern as a C string: it ends at the first NUL (measured against the baseline in the tests)
            pattern = pattern.split("\x00", 1)[0]
            clauses.append(f"{LOWER.format('data')} LIKE {LOWER.format('%s')} ESCAPE '\\'")
            values.append(pattern)
        post = any(f.get(k) not in (None, "") for k in ("pid", "immediate", "out_of_network", "segmentation")) or f.get("crc_bad")
        n = POST_CANDIDATES if post else limit
        # What binding the parameters does in SQLite, before anything is queried (OverflowError is not caught by do_GET: the
        # connection drops, and so does ours).
        for value in (f.get("event_id") if f.get("event_id") not in (None, "") else None, n):
            if isinstance(value, int) and not INT64_MIN <= value <= INT64_MAX:
                raise OverflowError("Python int too large to convert to SQLite INTEGER")
        if pattern is not None and length > LIKE_PATTERN_MAX:
            raise RuntimeError("LIKE or GLOB pattern too complex")           # sqlite3.OperationalError in the monolith: not caught either
        # SQLite binds NaN as NULL (nothing compares true); PostgreSQL orders NaN above every number.
        if any(isinstance(v, float) and math.isnan(v) for v in (since, until)):
            return None
        # PostgreSQL text cannot hold NUL; the monolith matches nothing for a NUL-containing string.
        if any(isinstance(v, str) and "\x00" in v for v in values[2:]):
            return None
        sql = f"SELECT {COLUMNS} FROM scte35 WHERE {' AND '.join(clauses)} ORDER BY ts DESC, id ASC LIMIT %s"
        return sql, (*values, None if n < 0 else n), bool(post)

    @staticmethod
    def _post_filter(f: dict[str, Any], rows: list[tuple], limit: int) -> list[dict[str, Any]]:
        """Store.scte35_list lines 547-571, verbatim (row -> dict is `dict(row)` of a sqlite3.Row)."""
        result = []
        for row in rows:
            row = dict(zip(LEGACY_KEYS, row))
            event = json.loads(row["data"])
            detail = event.get("detail") or {}
            if f.get("pid") not in (None, "") and event.get("pid") != int(f["pid"]):
                continue
            if f.get("immediate") in ("1", "0") and bool(detail.get("splice_immediate")) != (f["immediate"] == "1"):
                continue
            if f.get("out_of_network") in ("1", "0") and bool(scte35_direction(event)[0]) != (f["out_of_network"] == "1"):
                continue
            if f.get("segmentation") and not any(
                str(f["segmentation"]).lower() in label.lower() for label in Store._scte_labels(event)
            ):
                continue
            if f.get("crc_bad") and event.get("crc_ok") is not False:
                continue
            item = dict(row)
            item["data"] = event
            result.append(item)
            if len(result) >= limit:
                break
        return result

    def scte35_facets(self) -> dict[str, Any]:
        """Store.scte35_facets: all four counts over every row (cycle 23 U6; the PID and segmentation counts used to cover the newest 5 000).
        Equal counts order by the grouped column DESC, as the monolith now states explicitly. `data` is only needed for rows whose derived
        columns are not exact; the others are not transferred."""
        def run(conn: psycopg.Connection) -> tuple[list, list, list]:
            streams = conn.execute("SELECT stream_id, count(*) AS count FROM scte35 GROUP BY stream_id "
                                   "ORDER BY count DESC, stream_id DESC").fetchall()
            commands = conn.execute("SELECT command, count(*) AS count FROM scte35 GROUP BY command "
                                    "ORDER BY count DESC, command DESC").fetchall()
            recent = conn.execute("SELECT pid, seg_labels, derived_exact, CASE WHEN derived_exact THEN NULL ELSE data END FROM scte35 "
                                  "ORDER BY ts DESC, id ASC").fetchall()
            return streams, commands, recent

        streams, commands, recent = self._read(run)
        return {"streams": [{"stream_id": r[0], "count": r[1]} for r in streams],
                "commands": [{"command": r[0], "count": r[1]} for r in commands],
                **self._pid_label_facets(recent)}

    @staticmethod
    def _pid_label_facets(recent: list[tuple]) -> dict[str, Any]:
        pids, labels = Counter(), Counter()
        for pid, seg_labels, exact, data in recent:
            if exact:
                if pid is not None:
                    pids[pid] += 1
                labels.update(seg_labels)
            else:
                event = json.loads(data)
                if event.get("pid") is not None:
                    pids[event["pid"]] += 1
                labels.update(Store._scte_labels(event))
        return {"pids": [{"pid": pid, "count": count} for pid, count in sorted(pids.items())],
                "segmentation_types": [{"label": label, "count": count} for label, count in labels.most_common()]}

    # ------------------------------------------------------------------ /v1 reads
    def v1_events(self, f: dict[str, Any], limit: int, after: tuple[float, int] | None) -> list[dict[str, Any]]:
        clauses, values = ["ts >= %s", "ts <= %s"], [f["since"], f["until"]]
        for column in ("stream_id", "command", "event_id", "pid", "origin", "kind", "analysis_id"):
            if f.get(column) is not None:
                clauses.append(f"{column} = %s")
                values.append(f[column])
        for key, column in (("immediate", "splice_immediate"), ("out_of_network", "out_of_network")):
            if f.get(key) is not None:
                clauses.append(f"{column} = %s")
                values.append(f[key])
        if f.get("crc_bad"):
            clauses.append("crc_ok IS FALSE")
        if f.get("segmentation"):
            clauses.append("EXISTS (SELECT 1 FROM unnest(seg_labels) AS l WHERE strpos(lower(l), lower(%s)) > 0)")
            values.append(str(f["segmentation"]))
        if f.get("q"):
            clauses.append(f"{LOWER.format('data')} LIKE {LOWER.format('%s')} ESCAPE '\\'")
            values.append(_like_pattern(f["q"]))
        if after is not None:
            clauses.append("(ts < %s OR (ts = %s AND id > %s))")
            values.extend([after[0], after[0], after[1]])
        sql = (f"SELECT {COLUMNS}, origin, kind, analysis_id FROM scte35 WHERE {' AND '.join(clauses)} "
               "ORDER BY ts DESC, id ASC LIMIT %s")
        rows = self._read(lambda conn: conn.execute(sql, (*values, limit)).fetchall())
        return [self._v1_row(r) for r in rows]

    @staticmethod
    def _v1_row(r: tuple) -> dict[str, Any]:
        item = dict(zip(LEGACY_KEYS, r[:7]))
        item["data"] = json.loads(item["data"])
        item.update(origin=r[7], kind=r[8], analysis_id=r[9])
        return item

    def v1_event(self, row_id: int) -> dict[str, Any] | None:
        row = self._read(lambda conn: conn.execute(f"SELECT {COLUMNS}, origin, kind, analysis_id FROM scte35 WHERE id = %s",
                                                   (row_id,)).fetchone())
        return self._v1_row(row) if row else None

    def v1_facets(self, since: float, until: float) -> dict[str, Any]:
        def run(conn: psycopg.Connection) -> tuple[list, list, list]:
            streams = conn.execute("SELECT stream_id, count(*) AS count FROM scte35 WHERE ts >= %s AND ts <= %s GROUP BY stream_id "
                                   "ORDER BY count DESC, stream_id DESC", (since, until)).fetchall()
            commands = conn.execute("SELECT command, count(*) AS count FROM scte35 WHERE ts >= %s AND ts <= %s GROUP BY command "
                                    "ORDER BY count DESC, command DESC", (since, until)).fetchall()
            recent = conn.execute("SELECT pid, seg_labels, derived_exact, CASE WHEN derived_exact THEN NULL ELSE data END FROM scte35 "
                                  "WHERE ts >= %s AND ts <= %s ORDER BY ts DESC, id ASC LIMIT 5000", (since, until)).fetchall()
            return streams, commands, recent

        streams, commands, recent = self._read(run)
        return {"streams": [{"stream_id": r[0], "count": r[1]} for r in streams],
                "commands": [{"command": r[0], "count": r[1]} for r in commands],
                **self._pid_label_facets(recent)}

    def watch_states(self) -> dict[str, dict[str, Any]]:
        """Ad marker supervision (watch.py writes it): {stream_id: state}."""
        rows = self._read(lambda conn: conn.execute("SELECT stream_id, data FROM scte35_watch").fetchall())
        return {sid: json.loads(data) for sid, data in rows}

    # ------------------------------------------------------------------ ingest
    def last_seq(self, key: str = INGEST_KEY) -> int:
        with self._conn() as conn:
            conn.execute("INSERT INTO ingest_state (stream, last_seq) VALUES (%s, 0) ON CONFLICT DO NOTHING", (key,))
            return conn.execute("SELECT last_seq FROM ingest_state WHERE stream=%s", (key,)).fetchone()[0]

    def set_last_seq(self, seq: int, key: str = INGEST_KEY) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO ingest_state (stream, last_seq) VALUES (%s, %s) "
                         "ON CONFLICT (stream) DO UPDATE SET last_seq=excluded.last_seq, updated=now()", (key, seq))

    def apply_batch(self, ops: list[dict[str, Any]], max_seq: int, key: str = INGEST_KEY) -> ApplyResult:
        """One transaction: lock the cursor row (serialises two ingest pods), skip ops with seq <= last_seq, apply the rest in
        order, advance last_seq. Ops: {"op": "legacy"|"native"|"sync", "seq": n, ...} produced by ingest.decode()."""
        result = ApplyResult()
        with self._conn() as conn, conn.transaction():
            conn.execute("INSERT INTO ingest_state (stream, last_seq) VALUES (%s, 0) ON CONFLICT DO NOTHING", (key,))
            last = conn.execute("SELECT last_seq FROM ingest_state WHERE stream=%s FOR UPDATE", (key,)).fetchone()[0]
            result.last_seq = last
            for op in ops:
                if op["seq"] <= last:
                    continue
                kind = op["op"]
                if kind == "legacy":
                    outcome = self._upsert(conn, op["row"], op["derived"], op["seq"])
                    setattr(result, outcome, getattr(result, outcome) + 1)
                elif kind == "native":
                    got = conn.execute(INSERT_NATIVE_SQL, {**row_params(op["row"], op["derived"]), "seq": op["seq"]}).fetchone()
                    if got is None:
                        conflict = self._native_conflict(conn, op)
                        if conflict:
                            result.conflicting.append(conflict)
                        else:
                            result.noop += 1
                    else:
                        result.native_inserted += 1
                elif kind == "sync":
                    self._apply_sync(conn, op, result)
            new_last = max(last, max_seq)
            if new_last != last:
                conn.execute("UPDATE ingest_state SET last_seq=%s, updated=now() WHERE stream=%s", (new_last, key))
            result.last_seq = new_last
        return result

    @staticmethod
    def _native_conflict(conn: psycopg.Connection, op: dict[str, Any]) -> dict[str, Any] | None:
        """The insert hit ON CONFLICT (event_uuid). A redelivery carries the same payload: None (silent no-op). A different payload
        under the same event id is a lost event (two producers reused a key): describe it for the metric and the warning."""
        row = op["row"]
        stored = conn.execute("SELECT id, data, stream_id, ts, path FROM scte35 WHERE event_uuid = %s", (row["event_uuid"],)).fetchone()
        if stored is None or (stored[1], stored[2], stored[3], stored[4]) == (row["data"], row["stream_id"], row["ts"], row["path"]):
            return None
        return {"event_uuid": row["event_uuid"], "seq": op["seq"], "stored_id": stored[0], "stream_id": row["stream_id"],
                "analysis_id": row.get("analysis_id"), "stored_stream_id": stored[2]}

    @staticmethod
    def _upsert(conn: psycopg.Connection, row: dict[str, Any], derived: Derived, seq: int) -> str:
        """-> 'inserted' | 'replaced' | 'noop'"""
        got = conn.execute(UPSERT_LEGACY_SQL, {**row_params(row, derived), "seq": seq}).fetchone()
        if got is None:
            return "noop"
        return "inserted" if got[1] else "replaced"

    def _apply_sync(self, conn: psycopg.Connection, op: dict[str, Any], result: ApplyResult) -> None:
        keep: list[int] = []
        for row, derived in zip(op["rows"], op["derived"]):
            keep.append(row["id"])
            if self._upsert(conn, row, derived, op["seq"]) != "noop":
                result.sync_upserted += 1
        hi = min(op["to_id"], op["upto_id"])
        if hi >= op["from_id"]:
            result.sync_deleted += conn.execute(SYNC_DELETE_SQL, {"lo": op["from_id"], "hi": hi, "floor": op["floor_ts"],
                                                                  "keep": keep}).rowcount
        if op.get("window_start_ts") is not None:
            conn.execute("INSERT INTO meta (key, value) VALUES ('window_start_ts', %s) "
                         "ON CONFLICT (key) DO UPDATE SET value=excluded.value", (repr(float(op["window_start_ts"])),))

    # ------------------------------------------------------------------ anti-entropy
    def digest(self, floor_ts: float) -> tuple[dict[int, tuple[int, int]], int]:
        """({block: (count, sum(trunc(ts*1e6)))}, max legacy id) over LEGACY rows only. Same arithmetic as the bridge's SQLite query."""
        with self._conn() as conn:
            rows = conn.execute(f"SELECT id/{BLOCK} AS b, count(*), sum(trunc(ts*1000000)::bigint) FROM scte35 "
                                "WHERE origin='legacy' AND ts >= %s GROUP BY b", (floor_ts,)).fetchall()
            upto = conn.execute("SELECT coalesce(max(id), 0) FROM scte35 WHERE origin='legacy'").fetchone()[0]
        return {int(b): (int(c), int(s)) for b, c, s in rows}, int(upto)

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=%s", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (key, value))

    def meta_all(self) -> dict[str, str]:
        with self._conn() as conn:
            return dict(conn.execute("SELECT key, value FROM meta").fetchall())

    def stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            total, legacy = conn.execute("SELECT count(*), count(*) FILTER (WHERE origin='legacy') FROM scte35").fetchone()
            last = conn.execute("SELECT last_seq FROM ingest_state WHERE stream=%s", (INGEST_KEY,)).fetchone()
        return {"rows": total, "legacy_rows": legacy, "native_rows": total - legacy, "last_seq": last[0] if last else 0,
                "meta": self.meta_all()}

    # ------------------------------------------------------------------ report counts (cycle 22)
    def scte35_counts(self, sources: list[str] | None, start: float, end: float, retention_days: float, now: float | None = None) -> list[list[Any]]:
        from . import counts as C
        with self._conn() as conn:
            return C.counts(conn, sources, start, end, time.time() if now is None else now, retention_days)

    def refresh_counts(self, now: float, retention_days: float, counts_retention_days: float) -> dict[str, Any]:
        from . import counts as C
        with self._conn() as conn:
            return C.refresh(conn, now, retention_days, counts_retention_days)

    def prune(self, retention_days: float) -> int | None:
        """Hourly. Serialised by an advisory lock so every replica may run it."""
        with self._conn() as conn, conn.transaction():
            if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext('scte35-service:prune'))").fetchone()[0]:
                return None
            return conn.execute("DELETE FROM scte35 WHERE ts < extract(epoch from now()) - %s * 86400",
                                (float(retention_days),)).rowcount

    def purge_native(self, stream_id: str | None = None, before_ts: float | None = None, analysis_id: int | None = None) -> int:
        """Deletes native (analysis/probe) rows only. Legacy rows mirror legacy-core (anti-entropy would restore them)."""
        clauses, values = ["origin <> 'legacy'"], []
        if stream_id:
            clauses.append("stream_id=%s")
            values.append(stream_id)
        if analysis_id is not None:
            clauses.append("analysis_id=%s")
            values.append(analysis_id)
        if before_ts is not None:
            clauses.append("ts<%s")
            values.append(before_ts)
        with self._conn() as conn:
            return conn.execute("DELETE FROM scte35 WHERE " + " AND ".join(clauses), values).rowcount
