"""PostgreSQL access (psycopg 3). `PgStore` is also the `StoreAdapter` of the copied monitor code: `metric_series`, `bitrate_series`, `pid_rows`,
`srt_history` and `rows` run the SQL of streamscope/store.py in PostgreSQL and return lists of dicts with the legacy keys, key order and
Python types (design 1.2). Order-sensitive aggregates (AVG, float SUM) are called with `ORDER BY ts` so the running sum is taken in the
order SQLite takes it (index order); integer sums are cast to bigint (PostgreSQL returns numeric for sum(int8)).

Reads use a small pool of persistent connections (as scte35-service 1.0.2); writes and DDL use their own connections.
1.1.0: with `pool_max` > 0 EVERY connection of the process (reads, writes, DDL, the applier's persistent session) comes from one bounded
psycopg_pool pool (hard cap per pod, design docs/design/cycle14-scale-benchmark.md 11.2); `pool_max` = 0 keeps the 1.0.x behaviour.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row, tuple_row
from streamscope import history, link_loss, profiles

from . import channels
from . import schema as S
from .config import ORIGIN_LEGACY

# the seconds that may hold errors (link_loss.error_seconds); the index of them must be built with the same words
ERROR_PREDICATE = f"loss_ts_packets > 0 OR ses_flags & {link_loss.ERROR_FLAGS} <> 0"
ERROR_INDEX = "samples_1s_errors"

SERIES_KEYS = ("t",) + tuple(c for c, _ in S.SERIES_COLUMNS)


def series_exact_sql() -> str:
    parts = []
    for col, fn in S.SERIES_COLUMNS:
        parts.append(f"{fn}({col} ORDER BY ts) AS {col}" if fn in ("avg", "sum") else f"{fn}({col}) AS {col}")
    return ("SELECT floor(ts / %(b)s::float8)::bigint * %(b)s::bigint AS t, " + ", ".join(parts) +
            " FROM samples_1s WHERE source_key = %(k)s AND ts >= %(since)s AND ts <= %(until)s GROUP BY 1 ORDER BY 1")


def _partial_columns(rollup: bool) -> str:
    """Partial aggregates of a bucket, same positions for both tiers: n, bsum, bmin, bmax, dsum, dn, max_*..., sum_*..."""
    if rollup:
        cols = ["sum(n)", "sum(bitrate_sum)", "min(bitrate_min)", "max(bitrate_max)", "sum(pcr_drift_sum)", "sum(pcr_drift_n)"]
        cols += [f"max(max_{c})" for c in S.MAX_COLUMNS] + [f"sum(sum_{c})" for c in S.SUM_COLUMNS]
    else:
        cols = ["count(*)", "sum(bitrate_bps ORDER BY ts)", "min(bitrate_bps)", "max(bitrate_bps)", "sum(pcr_drift_ppm ORDER BY ts)", "count(pcr_drift_ppm)"]
        cols += [f"max({c})" for c in S.MAX_COLUMNS] + [f"sum({c})" for c in S.SUM_COLUMNS]
    return ", ".join(f"{c} AS p{i}" for i, c in enumerate(cols))


def partials_sql(rollup: bool) -> str:
    table, tcol = ("samples_1m", "minute") if rollup else ("samples_1s", "ts")
    return (f"SELECT floor({tcol} / %(b)s::float8)::bigint * %(b)s::bigint AS t, {_partial_columns(rollup)} FROM {table} "
            f"WHERE source_key = %(k)s AND {tcol} >= %(lo)s AND {tcol} < %(hi)s GROUP BY 1 ORDER BY 1")


N_PARTIAL = 6 + len(S.MAX_COLUMNS) + len(S.SUM_COLUMNS)


def merge_partials(a: list | None, b: list) -> list:
    """Combine two partial-aggregate lists of the same bucket (positions as _partial_columns)."""
    if a is None:
        return list(b)

    def add(x: Any, y: Any) -> Any:
        return y if x is None else x if y is None else x + y

    def pick(fn: Any, x: Any, y: Any) -> Any:
        return y if x is None else x if y is None else fn(x, y)

    out = [add(a[0], b[0]), add(a[1], b[1]), pick(min, a[2], b[2]), pick(max, a[3], b[3]), add(a[4], b[4]), add(a[5], b[5])]
    nm = len(S.MAX_COLUMNS)
    out += [pick(max, a[6 + i], b[6 + i]) for i in range(nm)]
    out += [add(a[6 + nm + i], b[6 + nm + i]) for i in range(len(S.SUM_COLUMNS))]
    return out


def finalize_series(t: int, p: list) -> dict[str, Any]:
    """A merged partial into the legacy metric_series row (same keys and order)."""
    nm = len(S.MAX_COLUMNS)
    maxes = dict(zip(S.MAX_COLUMNS, p[6:6 + nm]))
    sums = dict(zip(S.SUM_COLUMNS, p[6 + nm:]))
    row: dict[str, Any] = {"t": t}
    for col, fn in S.SERIES_COLUMNS:
        if col == "bitrate_bps":
            row[col] = p[1] / p[0] if p[0] else None
        elif col == "pcr_drift_ppm":
            row[col] = p[4] / p[5] if p[5] else None
        elif fn == "max":
            row[col] = maxes[col]
        else:
            row[col] = sums[col]
    return row


class PgStore:
    def __init__(self, url: str, schema: str = "public", connect_timeout: int = 5, pool_size: int = 4, pool_max_idle_s: float = 120.0,
                 raw_retention_hours: int = 192, retention_days: int = 30, ahead_hours: int = 48, ahead_days: int = 7,
                 pool_max: int = 0, pool_timeout_s: float = 5.0, app_name: str = "metrics-service", max_lifetime_s: float = 1800.0) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid schema {schema!r}")
        self.url, self.schema, self.connect_timeout = url, schema, connect_timeout
        self.pool_size, self.pool_max_idle_s = max(0, int(pool_size)), float(pool_max_idle_s)
        self.raw_retention_hours, self.retention_days = raw_retention_hours, retention_days
        self.ahead_hours, self.ahead_days = ahead_hours, ahead_days
        self._pool: list[tuple[psycopg.Connection, float]] = []
        self._pool_lock = threading.Lock()
        self.stats_counters = {"pool_connects": 0, "pool_reuses": 0, "pool_retries": 0}
        self.tl = threading.local()                    # per request: did an answer use the 1-minute rollups?
        self._keys: dict[str, int] = {}
        self._floor_cache = (0.0, 0.0)                 # (read at, raw_floor)
        self.clock = time.time
        self.pool_max, self.pool_timeout_s = max(0, int(pool_max)), float(pool_timeout_s)
        self.timeouts = 0
        self.borrowed = 0                              # connections lent out of the capped pool right now (readiness: busy is not down)
        self._borrow_lock = threading.Lock()
        self.hard_pool: Any = None
        if self.pool_max > 0:
            from psycopg_pool import ConnectionPool
            self.hard_pool = ConnectionPool(
                url, min_size=1, max_size=self.pool_max, timeout=self.pool_timeout_s, max_idle=self.pool_max_idle_s, max_lifetime=max_lifetime_s,
                name=app_name, check=ConnectionPool.check_connection, open=False,
                kwargs={"autocommit": True, "connect_timeout": connect_timeout, "application_name": app_name, "options": f"-c search_path={schema}",
                        "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 5, "keepalives_count": 3, "tcp_user_timeout": 10000})
            self.hard_pool.open(wait=False)

    # ------------------------------------------------------------------ connections
    def _connect(self, persistent: bool = False) -> psycopg.Connection:
        extra: dict[str, Any] = {}
        if persistent:
            extra = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 5, "keepalives_count": 3, "tcp_user_timeout": 10000}
        return psycopg.connect(self.url, connect_timeout=self.connect_timeout, autocommit=True,
                               options=f"-c search_path={self.schema}", **extra)

    def connect(self) -> psycopg.Connection:
        """A dedicated session for the applier (temp tables). Pooled mode: it counts against the cap until `release()`."""
        if self.hard_pool is not None:
            return self._getconn()
        return self._connect(persistent=True)

    def release(self, conn: psycopg.Connection) -> None:
        """Give a `connect()` session back (closed, so no temp table leaks into another borrower)."""
        if self.hard_pool is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            conn.close()
        except Exception:
            pass
        with self._borrow_lock:
            self.borrowed = max(0, self.borrowed - 1)
        try:
            self.hard_pool.putconn(conn)
        except Exception:
            pass

    def _getconn(self) -> psycopg.Connection:
        from psycopg_pool import PoolTimeout
        try:
            conn = self.hard_pool.getconn(timeout=self.pool_timeout_s)
        except PoolTimeout:
            self.timeouts += 1
            raise
        with self._borrow_lock:
            self.borrowed += 1
        return conn

    # ------------------------------------------------------------------ per-request wait budget (1.1.1)
    # A request may need several connections one after the other (series: source key, raw floor, the query; bitrates: up to five). psycopg_pool applies
    # `timeout` to EACH getconn, so a request could wait `timeout` several times over before its 503. The budget is the TOTAL time one request may spend
    # waiting for a connection (`pool_timeout_s`); time spent working on a connection does not count. Threads outside a request (writer, CronJobs) have no budget.
    MIN_WAIT_S = 0.01                    # psycopg_pool refuses timeout <= 0 even when a connection is idle; 10 ms still takes an idle one at once

    def _wait_budget(self) -> float:
        waited = getattr(self.tl, "waited", None)
        if waited is None:
            return self.pool_timeout_s
        return max(self.MIN_WAIT_S, self.pool_timeout_s - waited)

    def _note_wait(self, started: float) -> None:
        if getattr(self.tl, "waited", None) is not None:
            self.tl.waited += time.monotonic() - started

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        if self.hard_pool is not None:
            from psycopg_pool import PoolTimeout
            started = time.monotonic()
            try:
                with self.hard_pool.connection(timeout=self._wait_budget()) as conn:
                    self._note_wait(started)
                    with self._borrow_lock:
                        self.borrowed += 1
                    try:
                        yield conn
                    finally:
                        with self._borrow_lock:
                            self.borrowed = max(0, self.borrowed - 1)
            except PoolTimeout:
                self.timeouts += 1
                raise
            return
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def pool_stats(self) -> dict[str, int]:
        """size = open connections, in_use = borrowed (incl. the applier session), max = the cap, waiting = callers queued."""
        if self.hard_pool is None:
            return {"size": 0, "in_use": 0, "max": 0, "waiting": 0, "timeouts": self.timeouts}
        s = self.hard_pool.get_stats()
        size, avail = int(s.get("pool_size", 0)), int(s.get("pool_available", 0))
        return {"size": size, "in_use": max(0, size - avail), "max": int(s.get("pool_max", 0)),
                "waiting": int(s.get("requests_waiting", 0)), "timeouts": self.timeouts}

    def _take(self) -> tuple[psycopg.Connection, bool]:
        now = time.monotonic()
        conn, stale = None, []
        with self._pool_lock:
            while self._pool:
                candidate, since = self._pool.pop()
                if now - since > self.pool_max_idle_s or candidate.closed or candidate.broken:
                    stale.append(candidate)
                    continue
                conn = candidate
                break
        for c in stale:
            try:
                c.close()
            except Exception:
                pass
        if conn is not None:
            self.stats_counters["pool_reuses"] += 1
            return conn, True
        self.stats_counters["pool_connects"] += 1
        return self._connect(persistent=True), False

    def _give(self, conn: psycopg.Connection) -> None:
        if conn.closed or conn.broken or conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._pool_lock:
            if len(self._pool) < self.pool_size:
                self._pool.append((conn, time.monotonic()))
                return
        conn.close()

    def read(self, fn: Any) -> Any:
        """Run fn(cursor) on a pooled connection with dict rows. A broken pooled connection is replaced once."""
        if self.pool_size == 0 or self.hard_pool is not None:
            with self._conn() as c:
                with c.cursor(row_factory=dict_row) as cur:
                    return fn(cur)
        for attempt in (0, 1):
            conn, reused = self._take()
            try:
                with conn.cursor(row_factory=dict_row) as cur:
                    result = fn(cur)
            except psycopg.OperationalError:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and attempt == 0:
                    self.stats_counters["pool_retries"] += 1
                    continue
                raise
            except BaseException:
                self._give(conn)
                raise
            self._give(conn)
            return result
        raise psycopg.OperationalError("unreachable")

    def ping(self) -> None:
        with self._conn() as c:
            c.execute("SELECT 1")

    def _pool_exhausted(self) -> bool:
        """Somebody holds a connection and none is free: busy, not down. `borrowed` alone is not enough: it is raised only AFTER a caller got its connection, so
        while connections are handed from one waiter to the next it reads below the cap and a /readyz that waited its 1 s answered 503 for a busy pod (1.1.2)."""
        try:
            s = self.hard_pool.get_stats()
        except Exception:
            return False
        return self.borrowed >= 1 and int(s.get("pool_available", 0)) == 0      # someone holds a connection and none is free; a pool that cannot connect has nobody holding one

    def ready(self, wait_s: float = 1.0) -> bool:
        """Readiness: True when the database answers, AND when every connection of the capped pool is lent out (`borrowed` >= the cap), now or after waiting `wait_s`: a busy pool is a
        working pod (taking it out of the Service because it is busy would push its load onto the others). A database that does not answer raises psycopg.Error (a PoolTimeout while
        the pool is NOT at its cap too: -> 503). Never counts a PoolTimeout in `timeouts`."""
        if self.hard_pool is not None:
            from psycopg_pool import PoolTimeout
            if self.borrowed >= self.pool_max:
                return True
            try:
                with self.hard_pool.connection(timeout=wait_s) as conn:
                    conn.execute("SELECT 1")
            except PoolTimeout:
                if self.borrowed >= self.pool_max or self._pool_exhausted():
                    return True
                raise
            return True
        self.ping()
        return True

    def close_pool(self) -> None:
        if self.hard_pool is not None:
            try:
                self.hard_pool.close(timeout=5)
            except Exception:
                pass
        with self._pool_lock:
            pool, self._pool = self._pool, []
        for c, _ in pool:
            try:
                c.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ migrate
    def migrate(self) -> int:
        with self._conn() as c:
            if self.schema != "public":
                c.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            with c.transaction():
                c.execute(f"SELECT pg_advisory_xact_lock(hashtext('metrics-service-migrate-{self.schema}'))")
                c.execute(S.SCHEMA_SQL)
                c.execute(reports_schema())             # step 2 (cycle 22): report_15m, report_intervals, report_meta; expand only
                                                        # step 3 (2.2.0): per-second flags and report_ses; expand only
            self._error_index(c)
            return int(c.execute("SELECT max(v) FROM schema_version").fetchone()[0])

    def _error_index(self, c: psycopg.Connection) -> None:
        """The partial index `link_errors` reads (2.8.0): without it, a week of one channel is every heap page of a week of all
        channels. Built so that ingest is not blocked: an empty index on the parent (new partitions then get theirs when they
        are created), and for each existing partition CREATE INDEX CONCURRENTLY, which a partitioned table itself cannot do,
        then ATTACH. An interrupted run is continued by the next one."""
        lock = f"metrics-service-error-index-{self.schema}"
        # "try": a session waiting for this lock inside a statement would be waited for by CONCURRENTLY, a deadlock
        if not c.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (lock,)).fetchone()[0]:
            return
        try:
            index = f'"{self.schema}"."{ERROR_INDEX}"'
            done = c.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (index,)).fetchone()
            if done and done[0]:
                return
            on = f"(source_key, ts) WHERE {ERROR_PREDICATE}"
            c.execute("SET lock_timeout = '5s'")          # never stand in the queue in front of the writer for long
            c.execute(f'CREATE INDEX IF NOT EXISTS "{ERROR_INDEX}" ON ONLY "{self.schema}"."{S.RAW_TABLE}" {on}')
            missing = c.execute(
                "SELECT t.relname FROM pg_inherits p JOIN pg_class t ON t.oid = p.inhrelid WHERE p.inhparent = to_regclass(%s) AND NOT EXISTS "
                "(SELECT 1 FROM pg_inherits a JOIN pg_index x ON x.indexrelid = a.inhrelid WHERE a.inhparent = to_regclass(%s) "
                "AND x.indrelid = t.oid) ORDER BY t.relname DESC", (f'"{self.schema}"."{S.RAW_TABLE}"', index)).fetchall()
            for (part,) in missing:
                name = f"{part}_errors"
                child = f'"{self.schema}"."{name}"'
                try:
                    c.execute("SET lock_timeout = 0")     # CONCURRENTLY waits for older transactions and blocks no writer
                    left = c.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (child,)).fetchone()
                    if left and not left[0]:
                        c.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {child}")
                    c.execute(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON "{self.schema}"."{part}" {on}')
                    c.execute("SET lock_timeout = '5s'")
                    c.execute(f"ALTER INDEX {index} ATTACH PARTITION {child}")
                except psycopg.errors.UndefinedTable:
                    continue                              # the partition expired meanwhile
        finally:
            c.execute("RESET lock_timeout")
            c.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock,))

    def drop_schema(self) -> None:
        """Tests and the scratch pipeline only."""
        if self.schema == "public":
            raise ValueError("refusing to drop public")
        with self._conn() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._conn() as c:
            row = c.execute("SELECT value FROM meta WHERE key = %s", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO meta (key, value) VALUES (%s, %s::jsonb) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                      (key, json.dumps(value)))

    def window_starts(self) -> dict[str, float]:
        return self.get_meta("window_start_ts", {}) or {}

    def set_window_start(self, table: str, ts: float) -> None:
        with self._conn() as c, c.transaction():
            row = c.execute("SELECT value FROM meta WHERE key = 'window_start_ts' FOR UPDATE").fetchone()
            value = dict(row[0]) if row else {}
            value[table] = ts
            c.execute("INSERT INTO meta (key, value) VALUES ('window_start_ts', %s::jsonb) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                      (json.dumps(value),))

    def last_seq(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT last_seq FROM ingest_state WHERE name = 'TELEMETRY'").fetchone()[0])

    def set_last_seq(self, seq: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE ingest_state SET last_seq = %s, updated = now() WHERE name = 'TELEMETRY'", (seq,))

    # ------------------------------------------------------------------ sources
    def source_key(self, source_id: str) -> int | None:
        key = self._keys.get(source_id)
        if key is not None:
            return key
        row = self.read(lambda cur: cur.execute("SELECT source_key FROM sources WHERE source_id = %s", (source_id,)).fetchone())
        if row:
            self._keys[source_id] = row["source_key"]
            return row["source_key"]
        return None

    def source_ids(self) -> list[str]:
        return [r["source_id"] for r in self.read(lambda cur: cur.execute("SELECT source_id FROM sources ORDER BY source_id").fetchall())]

    def record_owner(self, source_id: str) -> tuple[int | None, float | None]:
        row = self.read(lambda cur: cur.execute("SELECT record_origin, record_ts FROM sources WHERE source_id = %s", (source_id,)).fetchone())
        return (row["record_origin"], row["record_ts"]) if row else (None, None)

    # ------------------------------------------------------------------ raw floor and tiers
    def raw_floor(self) -> float:
        """Lower bound of the oldest raw partition (meta `raw_floor`, written by the partition job); 0 = no limit known. Cached 10 s."""
        at, value = self._floor_cache
        now = self.clock()
        if now - at > 10.0:
            row = self.read(lambda cur: cur.execute("SELECT value FROM meta WHERE key = 'raw_floor'").fetchone())
            value = float(row["value"]) if row and row["value"] is not None else 0.0
            self._floor_cache = (now, value)
        return value

    def begin_request(self, already_waited: float = 0.0) -> None:
        self.tl.approx = False
        self.tl.waited = max(0.0, float(already_waited))    # the wait budget starts at accept(): time the handler thread needed to start counts (1.1.2; see _wait_budget)

    def end_request(self) -> None:
        self.tl.waited = None                           # a keep-alive thread must not carry a spent budget into non-request work

    def used_rollup(self) -> bool:
        return bool(getattr(self.tl, "approx", False))

    # ------------------------------------------------------------------ StoreAdapter: the queries of streamscope/store.py
    def metric_series(self, stream_id: str, since: float, bucket: float, until: float | None = None) -> list[dict[str, Any]]:
        key = self.source_key(stream_id)
        until = until if until is not None else time.time()
        if key is None:
            return []
        floor_ = self.raw_floor()
        params = {"b": bucket, "k": key, "since": since, "until": until}
        if floor_ <= since:
            return self.read(lambda cur: cur.execute(series_exact_sql(), params).fetchall())
        merged, upper = self._tiers(key, since, until, bucket, floor_)
        rows = [finalize_series(t, p) for t, p in sorted(merged.items())]
        if upper is not None:
            rows += self.read(lambda cur: cur.execute(series_exact_sql(), {**params, "since": upper}).fetchall())
        return rows

    def _tiers(self, key: int, since: float, until: float, bucket: float, floor_: float) -> tuple[dict[int, list], float | None]:
        """The window reaches below the raw floor. Returns (merged partials per bucket from samples_1m and the 1 s rows around the floor,
        the time from which the exact raw answer applies, None when the window ends below it). Only the bucket that contains the floor is
        a merge of both tiers; every bucket above it is the exact raw answer. Sets the request's `approximate` flag when rollups were used."""
        b = int(bucket)
        t0 = int(floor_ // b) * b                                  # bucket that contains the floor
        straddle_end = float(t0 + b) if t0 < floor_ else float(floor_)
        parts: dict[int, list] = {}

        def run(cur: Any) -> None:
            roll = cur.execute(partials_sql(True), {"b": b, "k": key, "lo": float(int(since // 60) * 60), "hi": min(until, floor_)}).fetchall()
            for r in roll:
                parts[r["t"]] = merge_partials(parts.get(r["t"]), [r[f"p{i}"] for i in range(N_PARTIAL)])
            if roll and straddle_end > floor_ and until >= floor_:
                raw = cur.execute(partials_sql(False), {"b": b, "k": key, "lo": max(since, floor_), "hi": min(until + 1e-9, straddle_end)}).fetchall()
                for r in raw:
                    parts[r["t"]] = merge_partials(parts.get(r["t"]), [r[f"p{i}"] for i in range(N_PARTIAL)])
        self.read(run)
        if parts:
            self.tl.approx = True
        # when no rollup rows exist the straddle bucket is part of the exact raw answer
        upper = (straddle_end if parts else max(since, floor_)) if until >= (straddle_end if parts else floor_) else None
        return parts, upper

    # ------------------------------------------------------------------ link loss (2.8.0, streamscope/link_loss.py)
    def link_errors(self, stream_id: str, since: float, until: float) -> list[float]:
        key = self.source_key(stream_id)
        if key is None:
            return []
        sql = ("SELECT ts FROM samples_1s WHERE source_key = %(k)s AND ts >= %(since)s AND ts <= %(until)s "
               f"AND ({ERROR_PREDICATE}) ORDER BY ts")           # literal, so that the partial index applies
        params = {"k": key, "since": since, "until": until}
        def run(cur: Any) -> list[float]:
            cur.row_factory = tuple_row                  # up to a row per second of a week: no dict each
            return [r[0] for r in cur.execute(sql, params).fetchall()]
        return self.read(run)

    def link_samples(self, stream_id: str, ranges: list[tuple[float, float]]) -> list[tuple]:
        """The samples (link_loss.ROW) of each range, in time order, each after the one sample before the range."""
        key = self.source_key(stream_id)
        if key is None:
            return []
        columns = ", ".join(link_loss.ROW)

        def run(cur: Any) -> list[tuple]:
            cur.row_factory = tuple_row
            out: list[tuple] = []
            for lo, hi in ranges:
                for sql, args in ((f"SELECT {columns} FROM samples_1s WHERE source_key = %s AND ts < %s ORDER BY ts DESC LIMIT 1",
                                   (key, lo)),
                                  (f"SELECT {columns} FROM samples_1s WHERE source_key = %s AND ts >= %s AND ts <= %s ORDER BY ts",
                                   (key, lo, hi))):
                    out += cur.execute(sql, args, binary=True).fetchall()
            return out
        return self.read(run)

    def link_buckets(self, stream_id: str, since: float, until: float, step: int) -> list[tuple]:
        key = self.source_key(stream_id)
        if key is None:
            return []
        sql = ("SELECT floor(ts / %(b)s::float8)::bigint * %(b)s::bigint AS t, sum(link_lost)::bigint AS lost, "
               "sum(link_dropped)::bigint AS dropped, max(link_rtt_ms)::float8 AS rtt FROM samples_1s WHERE source_key = %(k)s "
               "AND ts >= %(since)s AND ts <= %(until)s AND link_dropped IS NOT NULL GROUP BY 1 ORDER BY 1")
        params = {"b": step, "k": key, "since": since, "until": until}
        return self.read(lambda cur: [(r["t"], r["lost"], r["dropped"], r["rtt"]) for r in cur.execute(sql, params).fetchall()])

    def bitrate_series(self, stream_id: str, since: float, until: float, bucket: int) -> list[dict[str, Any]]:
        key = self.source_key(stream_id)
        if key is None:
            return []
        sql = ("SELECT floor(ts / %(b)s::float8)::bigint * %(b)s::bigint AS t, avg(bitrate_bps ORDER BY ts) AS avg, min(bitrate_bps) AS min, "
               "max(bitrate_bps) AS max FROM samples_1s WHERE source_key = %(k)s AND ts >= %(since)s AND ts <= %(until)s GROUP BY 1 ORDER BY 1")
        params = {"b": bucket, "k": key, "since": since, "until": until}
        floor_ = self.raw_floor()
        if floor_ <= since or bucket < 60:
            return self.read(lambda cur: cur.execute(sql, params).fetchall())
        merged, upper = self._tiers(key, since, until, bucket, floor_)
        rows = [{"t": t, "avg": p[1] / p[0] if p[0] else None, "min": p[2], "max": p[3]} for t, p in sorted(merged.items())]
        if upper is not None:
            rows += self.read(lambda cur: cur.execute(sql, {**params, "since": upper}).fetchall())
        return rows

    def learn_samples(self, stream_id: str, since: float, until: float) -> list[tuple]:
        """Raw 1 s samples for "learn normal" (streamscope.profiles.COLUMNS), at most as far back as raw rows are kept.
        A source without telemetry has no rows: this service does not know the list of channels."""
        key = self.source_key(stream_id)
        if key is None:
            return []
        with self._conn() as c:
            since = max(since, channels.removed(c).get(stream_id, 0.0))       # not an earlier channel's samples
            return c.execute(f"SELECT {', '.join(profiles.COLUMNS)} FROM samples_1s WHERE source_key = %s AND ts > %s AND ts <= %s "
                             "ORDER BY ts", (key, since, until)).fetchall()

    def column_rows(self, stream_id: str, lo: float, hi: float, step: int, fields: list[str]) -> list[dict[str, Any]]:
        """Timeline columns (streamscope.history): per bucket of [lo, hi) the statistics of the given metrics columns, as the SQLite store.
        For steps of whole minutes the complete minutes come from samples_1m (up to the roll-up watermark) and only the rest from 1 s rows,
        so 7 and 30 days do not aggregate millions of rows. A statistic the roll-up does not keep (avg and min of a maximum) is None."""
        key = self.source_key(stream_id)
        fields = [f for f in fields if f in history.SERIES_FIELDS]
        if key is None:
            return []
        split = lo
        if step % 60 == 0:
            row = self.read(lambda cur: cur.execute("SELECT value FROM meta WHERE key = 'rollup_watermark'").fetchone())
            if row and row["value"] is not None:
                split = max(lo, min(hi, float(row["value"])))
        cells: dict[int, dict[str, Any]] = {}

        def merge(t: int, n: int, field: str, total: Any, low: Any, high: Any, rolled: bool) -> None:
            cell = cells.setdefault(t, {"n": 0, "f": {}})
            old = cell["f"].get(field)
            if old is None:
                cell["f"][field] = [n, total, low, high, rolled]
                return
            old[0] += n
            old[1] = total if old[1] is None else old[1] if total is None else old[1] + total
            old[2] = low if old[2] is None else old[2] if low is None else min(old[2], low)
            old[3] = high if old[3] is None else old[3] if high is None else max(old[3], high)
            old[4] = old[4] or rolled

        def select(cur: Any, rolled: bool, a: float, b: float) -> None:
            tcol, table = ("minute", "samples_1m") if rolled else ("ts", "samples_1s")
            cols = []
            for i, f in enumerate(fields):
                kind = history.SERIES_FIELDS[f]
                if not rolled:
                    cols += [f"count({f}) AS n{i}", f"sum({f}) AS s{i}", f"min({f}) AS lo{i}", f"max({f}) AS hi{i}"]
                elif f == "bitrate_bps":
                    cols += [f"sum(n) AS n{i}", f"sum(bitrate_sum) AS s{i}", f"min(bitrate_min) AS lo{i}", f"max(bitrate_max) AS hi{i}"]
                elif kind == "avg":
                    cols += [f"sum(pcr_drift_n) AS n{i}", f"sum(pcr_drift_sum) AS s{i}", f"NULL AS lo{i}", f"NULL AS hi{i}"]
                elif kind == "max":
                    cols += [f"0 AS n{i}", f"NULL AS s{i}", f"NULL AS lo{i}", f"max(max_{f}) AS hi{i}"]
                else:
                    cols += [f"0 AS n{i}", f"sum(sum_{f}) AS s{i}", f"NULL AS lo{i}", f"NULL AS hi{i}"]
            count = "sum(n)" if rolled else "count(*)"
            sql = (f"SELECT floor({tcol} / %(b)s::float8)::bigint * %(b)s::bigint AS t, {count} AS n, {', '.join(cols)} FROM {table} "
                   f"WHERE source_key = %(k)s AND {tcol} >= %(lo)s AND {tcol} < %(hi)s GROUP BY 1")
            for r in cur.execute(sql, {"b": step, "k": key, "lo": a, "hi": b}).fetchall():
                t = int(r["t"])
                for i, f in enumerate(fields):
                    merge(t, int(r[f"n{i}"] or 0), f, r[f"s{i}"], r[f"lo{i}"], r[f"hi{i}"], rolled)
                cells[t]["n"] += int(r["n"])

        def run(cur: Any) -> None:
            if split > lo:
                select(cur, True, lo, split)
            if hi > split:
                select(cur, False, split, hi)
        self.read(run)
        if split > lo and cells:
            self.tl.approx = True

        out = []
        for t in sorted(cells):
            row: dict[str, Any] = {"t": t, "n": cells[t]["n"]}
            for f, (n, total, low, high, rolled) in cells[t]["f"].items():
                partial = rolled and history.SERIES_FIELDS[f] != "avg" and f != "bitrate_bps"
                row[f"{f}.avg"] = float(total) / n if total is not None and n and not partial else None
                row[f"{f}.min"] = None if partial else low
                row[f"{f}.max"] = high
                row[f"{f}.sum"] = total
            out.append(row)
        return out

    def min_step(self, since: float) -> int:
        """Below the raw floor only samples_1m is left: the Timeline asks for whole minutes there."""
        return 60 if since < self.raw_floor() else 1

    def pid_columns(self, stream_id: str, lo: float, hi: float, step: int, listed: list[int] | None) -> list[dict[str, Any]]:
        """As the SQLite store: per bucket and PID sum/min/max/count of the stored 1-minute averages, and `total`, the minutes of the bucket."""
        key = self.source_key(stream_id)
        if key is None:
            return []
        pid = "CASE WHEN pid = ANY(%(listed)s) THEN pid ELSE -1 END" if listed else "pid"
        source = (f"(SELECT ts, {pid} AS pid, sum(bitrate) AS bitrate FROM pid_1m WHERE source_key = %(k)s AND ts >= %(lo)s AND ts < %(hi)s "
                  "GROUP BY ts, 2) AS minutes")
        bucket = "floor(ts / %(b)s::float8)::bigint * %(b)s::bigint"
        params = {"b": step, "k": key, "lo": lo, "hi": hi, "listed": listed}

        def run(cur: Any) -> list[dict[str, Any]]:
            totals = {r["t"]: r["total"] for r in cur.execute(f"SELECT {bucket} AS t, count(DISTINCT ts) AS total FROM {source} GROUP BY 1",
                                                              params).fetchall()}
            rows = cur.execute(f"SELECT {bucket} AS t, pid, sum(bitrate) AS sum, min(bitrate) AS min, max(bitrate) AS max, count(*) AS count "
                               f"FROM {source} GROUP BY 1, pid ORDER BY 1, pid", params).fetchall()
            return [{**r, "total": totals[r["t"]]} for r in rows]
        return self.read(run)

    def pid_rows(self, stream_id: str, since: float, until: float | None = None, bucket: int = 60) -> list[dict[str, Any]]:
        key = self.source_key(stream_id)
        if key is None:
            return []
        sql = ("SELECT floor(ts / %(b)s::float8)::bigint * %(b)s::bigint AS ts, pid, avg(bitrate ORDER BY ts) AS bitrate FROM pid_1m "
               "WHERE source_key = %(k)s AND ts >= %(since)s AND ts <= %(until)s GROUP BY 1, pid ORDER BY 1, pid")
        return self.read(lambda cur: cur.execute(sql, {"b": bucket, "k": key, "since": since, "until": until if until is not None else time.time()}).fetchall())

    def srt_history(self, stream_id: str, since: float, until: float, bucket: int) -> list[dict[str, Any]]:
        key = self.source_key(stream_id)
        bucket = max(60, bucket)
        if key is None:
            return []
        sql = ("SELECT floor(ts / %(b)s::float8)::bigint * %(b)s::bigint AS t, sum(samples)::bigint AS seconds, sum(rtt_n)::bigint AS rtt_samples, "
               "sum(rtt_sum ORDER BY ts) / NULLIF(sum(rtt_n)::bigint, 0) AS rtt_ms, min(rtt_min) AS rtt_min_ms, max(rtt_max) AS rtt_max_ms, "
               "sum(buffer_sum ORDER BY ts) / NULLIF(sum(samples)::bigint, 0) AS buffer_ms, sum(latency_sum ORDER BY ts) / NULLIF(sum(samples)::bigint, 0) AS latency_ms, "
               "sum(rate_sum ORDER BY ts) / NULLIF(sum(samples)::bigint, 0) AS rate_mbps, sum(packets_unique)::bigint AS \"packetsUnique\", "
               "sum(packets_lost)::bigint AS \"packetsLost\", sum(packets_dropped)::bigint AS \"packetsDropped\", "
               "sum(packets_retransmitted)::bigint AS \"packetsRetransmitted\", sum(packets_belated)::bigint AS \"packetsBelated\" "
               "FROM srt_1m WHERE source_key = %(k)s AND ts >= %(since)s AND ts <= %(until)s GROUP BY 1 ORDER BY 1")
        return self.read(lambda cur: cur.execute(sql, {"b": bucket, "k": key, "since": int(since // 60) * 60, "until": until}).fetchall())

    def rows(self, table: str, stream_id: str | None = None, since: float | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Store.rows for the metrics table: SELECT * ... ORDER BY ts DESC LIMIT n, rows as dicts in table column order."""
        if table != "metrics":
            raise ValueError("invalid table")
        cols = ", ".join(f"t.{c}" for c in S.ROW_COLUMNS)
        lim = None if limit < 0 else limit              # SQLite treats a negative LIMIT as no limit
        if stream_id:
            key = self.source_key(stream_id)
            if key is None:
                return []
            sql = (f"SELECT t.ts, %(sid)s::text AS stream_id, {cols} FROM samples_1s t WHERE t.source_key = %(k)s "
                   f"{'AND t.ts >= %(since)s' if since else ''} ORDER BY t.ts DESC LIMIT %(limit)s")
            return self.read(lambda cur: cur.execute(sql, {"sid": stream_id, "k": key, "since": since, "limit": lim}).fetchall())
        sql = (f"SELECT x.ts, x.stream_id, {', '.join(f'x.{c}' for c in S.ROW_COLUMNS)} FROM (SELECT s.source_id AS stream_id, l.* FROM sources s "
               f"CROSS JOIN LATERAL (SELECT t.ts, {cols} FROM samples_1s t WHERE t.source_key = s.source_key "
               f"{'AND t.ts >= %(since)s' if since else ''} ORDER BY t.ts DESC LIMIT %(limit)s) l) x ORDER BY x.ts DESC LIMIT %(limit)s")
        return self.read(lambda cur: cur.execute(sql, {"since": since, "limit": lim}).fetchall())

    # ------------------------------------------------------------------ anti-entropy digest (origin legacy only)
    def digest(self, table: str, floor_ts: float, upto_ts: float, streams: list[str] | None = None) -> dict[tuple[str, int], tuple[int, int]]:
        """Per (stream, hour): (count, sum) of the same hash the bridge computes in SQLite (legacy_bridge.tstail.digest)."""
        h = "(trunc(t.ts * 1000000)::bigint %% 1000000007)"
        where = "t.origin = %(o)s AND t.ts >= %(lo)s AND t.ts < %(hi)s"
        if streams is not None:
            where += " AND s.source_id = ANY(%(streams)s)"
        if table == "metrics":
            sql = (f"SELECT s.source_id, floor(t.ts / 3600)::bigint AS h, count(DISTINCT t.ts) AS c, sum(DISTINCT {h})::bigint AS v "
                   f"FROM samples_1s t JOIN sources s USING (source_key) WHERE {where} GROUP BY 1, 2")
        elif table == "pid_metrics":
            sql = (f"SELECT source_id, h, count(*) AS c, sum(v)::bigint AS v FROM (SELECT DISTINCT s.source_id, t.ts, t.pid, floor(t.ts / 3600)::bigint AS h, "
                   f"{h} * 16384 + (t.pid %% 16384) AS v FROM pid_1m t JOIN sources s USING (source_key) WHERE {where}) d GROUP BY 1, 2")
        elif table == "srt_metrics":
            sql = (f"SELECT s.source_id, floor(t.ts / 3600)::bigint AS h, count(*) AS c, sum({h} + t.samples)::bigint AS v "
                   f"FROM srt_1m t JOIN sources s USING (source_key) WHERE {where} GROUP BY 1, 2")
        else:
            raise ValueError(f"unknown table {table}")
        rows = self.read(lambda cur: cur.execute(sql, {"o": ORIGIN_LEGACY, "lo": floor_ts, "hi": upto_ts, "streams": streams}).fetchall())
        return {(r["source_id"], int(r["h"])): (int(r["c"]), int(r["v"])) for r in rows}

    # ------------------------------------------------------------------ stats and admin
    def park(self, op: dict[str, Any], error: str, attempts: int) -> None:
        """Dead-letter a message the writer could not apply deterministically (own transaction; the caller advances the cursor afterwards)."""
        with self._conn() as c:
            c.execute("INSERT INTO dead_letter (seq, op, source_id, error, attempts, payload) VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
                      (op.get("seq", 0), op.get("op"), op.get("source_id"), error[:500], attempts, json.dumps(op, default=repr)))

    def dead_letter_summary(self) -> dict[str, Any]:
        with self._conn() as c:
            n, last = c.execute("SELECT count(*), max(seq) FROM dead_letter").fetchone()
        return {"count": int(n), "last_seq": int(last) if last is not None else None}

    def stats(self) -> dict[str, Any]:
        def run(cur: Any) -> dict[str, Any]:
            counts = {}
            for t in (S.RAW_TABLE, S.MINUTE_TABLE, S.PID_TABLE, S.SRT_TABLE):
                counts[t] = int(cur.execute(f"SELECT COALESCE(sum(GREATEST(reltuples, 0)), 0)::bigint AS n FROM pg_class c JOIN pg_inherits i ON i.inhrelid = c.oid "
                                            f"WHERE i.inhparent = %s::regclass", (t,)).fetchone()["n"])
            meta = {r["key"]: r["value"] for r in cur.execute("SELECT key, value FROM meta").fetchall()}
            seq = cur.execute("SELECT last_seq FROM ingest_state WHERE name = 'TELEMETRY'").fetchone()["last_seq"]
            n = cur.execute("SELECT count(*) AS n FROM sources").fetchone()["n"]
            return {"counts": counts, "meta": meta, "last_seq": int(seq), "sources": int(n)}
        return self.read(run)

    def purge(self, stream_id: str | None) -> dict[str, int]:
        """Every tier and origin (cycle 11 owner contract with the confirmation field). stream_id None = all."""
        deleted: dict[str, int] = {}
        self.tl.report_purge = None
        with self._conn() as c:
            key = None
            if stream_id is not None:
                row = c.execute("SELECT source_key FROM sources WHERE source_id = %s", (stream_id,)).fetchone()
                if not row:
                    return {t: 0 for t in (S.RAW_TABLE, S.MINUTE_TABLE, S.PID_TABLE, S.SRT_TABLE)}
                key = row[0]
            for t in (S.RAW_TABLE, S.MINUTE_TABLE, S.PID_TABLE, S.SRT_TABLE, "rollup_dirty"):
                if key is None:
                    deleted[t] = c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] if t == "rollup_dirty" else self._count_all(c, t)
                    c.execute(f"TRUNCATE {t}")
                else:
                    deleted[t] = c.execute(f"DELETE FROM {t} WHERE source_key = %s", (key,)).rowcount
            report = {}                                 # cycle 22: report aggregates, returned under their own key (the `deleted` keys stay as they were)
            for t in ("report_15m", "report_intervals"):
                report[t] = c.execute(f"DELETE FROM {t}" + (" WHERE source_key = %s" if key is not None else ""), (key,) if key is not None else ()).rowcount
            for t in ("report_ses", "report_dirty"):
                c.execute(f"DELETE FROM {t}" + (" WHERE source_key = %s" if key is not None else ""), (key,) if key is not None else ())
            self.tl.report_purge = report               # per request thread; the API adds it as `report_aggregates_deleted`
            if key is None:
                c.execute("DELETE FROM report_meta")
                c.execute("UPDATE sources SET record_origin = NULL, record_ts = NULL, last_boot = NULL")
            else:
                c.execute("DELETE FROM report_meta WHERE key IN (%s, %s)", (f"bf:{stream_id}", f"bf_lo:{stream_id}"))     # nothing left to backfill
                c.execute("INSERT INTO report_meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                          (f"live:{stream_id}", float(int(self.clock() // 900) * 900)))                                # the live rollup resumes now
                c.execute("UPDATE sources SET record_origin = NULL, record_ts = NULL, last_boot = NULL WHERE source_key = %s", (key,))
        return deleted

    @staticmethod
    def _count_all(c: psycopg.Connection, table: str) -> int:
        return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def reports_schema() -> str:
    from .reports import SCHEMA_SQL, SCHEMA_SQL_3, SCHEMA_SQL_4
    return SCHEMA_SQL + SCHEMA_SQL_3 + SCHEMA_SQL_4


def finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
