"""PostgreSQL access (psycopg 3). Table `alarms` mirrors legacy's, with the differences that keep the JSON identical
(design 1.1): text columns COLLATE "C" (SQLite BINARY order), truncating bucket arithmetic, explicit tie-breaking ORDER BYs.

One short-lived connection per operation (autocommit; explicit transactions where several statements must be atomic).
1.1.0: with `pool_max` > 0 the connections come from ONE bounded psycopg_pool pool per process instead (hard cap per pod, design
docs/design/cycle14-scale-benchmark.md 11.2); `pool_max` = 0 keeps the 1.0.x connection-per-operation behaviour (unit tests, tools).
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

import psycopg
from streamscope import history, tr101290
from streamscope import store as shared

from .config import BLOCK

SCHEMA_VERSION = 1
COLUMNS = "id, ts, stream_id, priority, code, message, pid, value, acknowledged"      # legacy `SELECT *` order
LEGACY_KEYS = ("id", "ts", "stream_id", "priority", "code", "message", "pid", "value", "acknowledged")
INGEST_KEY = "EVENTS"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS alarms (
  id           bigint PRIMARY KEY,
  ts           double precision NOT NULL,
  stream_id    text COLLATE "C" NOT NULL,
  priority     integer NOT NULL,
  code         text COLLATE "C" NOT NULL,
  message      text NOT NULL,
  pid          integer,
  value        double precision,
  acknowledged integer NOT NULL DEFAULT 0,
  acked_at     timestamptz, acked_by text,
  origin       text NOT NULL CHECK (origin IN ('legacy','probe')),
  event_id     uuid UNIQUE,
  src_seq      bigint NOT NULL,
  received_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE SEQUENCE IF NOT EXISTS alarms_native_id START {base};
CREATE INDEX IF NOT EXISTS alarms_ts         ON alarms (ts);
CREATE INDEX IF NOT EXISTS alarms_stream_ts  ON alarms (stream_id, ts);
CREATE INDEX IF NOT EXISTS alarms_code_ts    ON alarms (code, ts);
CREATE INDEX IF NOT EXISTS alarms_prio_ts    ON alarms (priority, ts);
CREATE INDEX IF NOT EXISTS alarms_pid_ts     ON alarms (pid, ts) WHERE pid IS NOT NULL;
CREATE INDEX IF NOT EXISTS alarms_last_msg   ON alarms (stream_id, code, pid, ts DESC);
CREATE TABLE IF NOT EXISTS ingest_state (stream text PRIMARY KEY, last_seq bigint NOT NULL, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
  id bigserial PRIMARY KEY, subject text NOT NULL, msg_id text NOT NULL UNIQUE,
  payload text NOT NULL, created timestamptz NOT NULL DEFAULT now(), attempts int NOT NULL DEFAULT 0
);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
"""

UPSERT_LEGACY_SQL = """
INSERT INTO alarms (id, ts, stream_id, priority, code, message, pid, value, acknowledged, origin, event_id, src_seq)
VALUES (%(id)s, %(ts)s, %(stream_id)s, %(priority)s, %(code)s, %(message)s, %(pid)s, %(value)s, 0, 'legacy', %(event_id)s, %(seq)s)
ON CONFLICT (id) DO UPDATE SET ts=excluded.ts, stream_id=excluded.stream_id, priority=excluded.priority, code=excluded.code,
  message=excluded.message, pid=excluded.pid, value=excluded.value, event_id=excluded.event_id, src_seq=excluded.src_seq,
  origin='legacy', acknowledged=0, acked_at=NULL, acked_by=NULL, received_at=clock_timestamp()
WHERE alarms.ts IS DISTINCT FROM excluded.ts
RETURNING id, (xmax = 0) AS inserted
"""
INSERT_PROBE_SQL = """
INSERT INTO alarms (id, ts, stream_id, priority, code, message, pid, value, acknowledged, origin, event_id, src_seq)
VALUES (nextval('alarms_native_id'), %(ts)s, %(stream_id)s, %(priority)s, %(code)s, %(message)s, %(pid)s, %(value)s, 0, 'probe', %(event_id)s, %(seq)s)
ON CONFLICT (event_id) DO NOTHING
RETURNING id
"""
SYNC_DELETE_SQL = """
DELETE FROM alarms WHERE origin='legacy' AND id BETWEEN %(lo)s AND %(hi)s AND ts >= %(floor)s AND id <> ALL(%(keep)s::bigint[])
"""
INSERT_OUTBOX_SQL = "INSERT INTO outbox (subject, msg_id, payload) VALUES (%s, %s, %s) ON CONFLICT (msg_id) DO NOTHING"


@dataclass
class ApplyResult:
    inserted: int = 0
    replaced: int = 0
    noop: int = 0
    probe_inserted: int = 0
    sync_upserted: int = 0
    sync_deleted: int = 0
    last_seq: int = 0


def recorded_event(row: dict[str, Any], origin: str, producer: str) -> tuple[str, str, str]:
    """(subject, msg_id, payload) for si.v1.alarm.recorded."""
    msg_id = f"alarm-service/alarms/{row['id']}/{row['ts']!r}/recorded"
    env = {"schema": "si.alarm.recorded", "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, msg_id)), "ts": row["ts"],
           "source_id": row["stream_id"], "producer": producer,
           "data": {"alarm_id": row["id"], "origin": origin, "priority": row["priority"], "code": row["code"],
                    "message": row["message"], "pid": row["pid"], "value": row["value"]}}
    return "si.v1.alarm.recorded", msg_id, json.dumps(env, separators=(",", ":"))


def acked_event(action: str, count: int, by: str | None, producer: str, ids: list[int] | None = None,
                filt: dict[str, Any] | None = None) -> tuple[str, str, str]:
    event_id = str(uuid.uuid4())
    data: dict[str, Any] = {"action": action, "by": by, "count": count}
    if ids is not None:
        data["ids"] = ids
    if filt is not None:
        data["filter"] = filt
    env = {"schema": "si.alarm.acked", "v": 1, "id": event_id, "ts": time.time(), "source_id": "alarm-service",
           "producer": producer, "data": data}
    return "si.v1.alarm.acked", f"alarm-service/acked/{event_id}", json.dumps(env, separators=(",", ":"))


class PgStore:
    """`pool_max` > 0: hard cap of server connections per process (lazy, min 1, recycled after `max_lifetime_s`; psycopg_pool closes ONE idle connection per
    `max_idle_s` tick, so going from the cap back to min_size takes up to 3 x max_idle_s with a cap of 3: 1.1.1 default 30 s, it was 120 s = up to 6 min);
    a caller that cannot get one within `pool_timeout_s` gets psycopg_pool.PoolTimeout (an OperationalError; the API answers 503 + Retry-After).
    application_name = `app_name` (api / ingest) so pg_stat_activity shows who holds what."""

    def __init__(self, url: str, schema: str = "public", id_base: int = 1_000_000_000, producer: str = "alarm-service@0",
                 connect_timeout: int = 5, pool_max: int = 0, pool_timeout_s: float = 5.0, app_name: str = "alarm-service",
                 max_idle_s: float = 30.0, max_lifetime_s: float = 1800.0) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid schema {schema!r}")
        if pool_max < 0:
            raise ValueError("pool_max must be >= 0")
        self.url, self.schema, self.id_base, self.producer, self.connect_timeout = url, schema, int(id_base), producer, connect_timeout
        self.pool_max, self.pool_timeout_s, self.app_name = int(pool_max), float(pool_timeout_s), app_name
        self.timeouts = 0
        self.borrowed = 0                                 # connections lent out of the capped pool right now (readiness: busy is not down)
        self._borrow_lock = threading.Lock()
        self.tl = threading.local()                       # per request: time already spent waiting for a pool connection (1.1.1)
        self.pool: Any = None
        if self.pool_max > 0:
            from psycopg_pool import ConnectionPool
            self.pool = ConnectionPool(url, min_size=1, max_size=self.pool_max, timeout=self.pool_timeout_s, max_idle=max_idle_s,
                                       max_lifetime=max_lifetime_s, name=app_name, check=ConnectionPool.check_connection, open=False,
                                       kwargs={"autocommit": True, "connect_timeout": connect_timeout, "application_name": app_name,
                                               "options": f"-c search_path={schema}"})
            self.pool.open(wait=False)

    # ------------------------------------------------------------------ per-request wait budget (1.1.1)
    # psycopg_pool applies `timeout` to EACH getconn, so a request that needs several connections one after the other could wait `timeout` several times over
    # before its 503. The budget is the TOTAL time one request may spend waiting for a connection; working on a borrowed connection does not count.
    # Threads outside a request (ingest loop, outbox publisher, migrate) have no budget and always get the full timeout.
    MIN_WAIT_S = 0.01                    # psycopg_pool refuses timeout <= 0 even when a connection is idle

    def begin_request(self, already_waited: float = 0.0) -> None:
        self.tl.waited = max(0.0, float(already_waited))      # the budget starts at accept(): handler thread start-up counts (1.1.2)

    def end_request(self) -> None:
        self.tl.waited = None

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
        if self.pool is not None:
            from psycopg_pool import PoolTimeout
            started = time.monotonic()
            try:
                with self.pool.connection(timeout=self._wait_budget()) as conn:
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
        conn = psycopg.connect(self.url, connect_timeout=self.connect_timeout, autocommit=True,
                               options=f"-c search_path={self.schema}")
        try:
            yield conn
        finally:
            conn.close()

    def pool_stats(self) -> dict[str, int]:
        """size = open connections, in_use = borrowed, max = the cap, waiting = callers queued, timeouts = PoolTimeouts so far."""
        if self.pool is None:
            return {"size": 0, "in_use": 0, "max": 0, "waiting": 0, "timeouts": self.timeouts}
        s = self.pool.get_stats()
        size, avail = int(s.get("pool_size", 0)), int(s.get("pool_available", 0))
        return {"size": size, "in_use": max(0, size - avail), "max": int(s.get("pool_max", 0)),
                "waiting": int(s.get("requests_waiting", 0)), "timeouts": self.timeouts}

    def close(self) -> None:
        if self.pool is not None:
            try:
                self.pool.close(timeout=5)
            except Exception:
                pass

    # ------------------------------------------------------------------ schema / health
    def migrate(self) -> int:
        """Idempotent, expand-only, safe to run concurrently."""
        with self._conn() as conn:
            if self.schema != "public":
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            conn.execute("SELECT pg_advisory_lock(727107)")
            try:
                conn.execute(SCHEMA_SQL.format(base=self.id_base))
                from .counts import SCHEMA_SQL as COUNTS_SQL
                conn.execute(COUNTS_SQL)                      # step 2 (cycle 22): alarm_counts_15m, expand only
                for statement in shared.incident_schema("bigserial PRIMARY KEY", "double precision"):
                    conn.execute(statement)                   # step 3 (2.7.0): incidents, expand only
                conn.execute("INSERT INTO schema_version VALUES (3) ON CONFLICT DO NOTHING")
            finally:
                conn.execute("SELECT pg_advisory_unlock(727107)")
            return conn.execute("SELECT max(v) FROM schema_version").fetchone()[0]

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1 FROM alarms LIMIT 1")

    def _pool_exhausted(self) -> bool:
        """Somebody holds a connection and none is free: busy, not down. `borrowed` alone is not enough: it is raised only AFTER a caller got its connection, so
        while connections are handed from one waiter to the next it reads below the cap and a /readyz that waited its 1 s answered 503 for a busy pod (1.1.2)."""
        try:
            s = self.pool.get_stats()
        except Exception:
            return False
        return self.borrowed >= 1 and int(s.get("pool_available", 0)) == 0      # someone holds a connection and none is free; a pool that cannot connect has nobody holding one

    def ready(self, wait_s: float = 1.0) -> bool:
        """Readiness: True when the database answers, AND when every connection of the capped pool is lent out (`borrowed` >= the cap), now or after waiting `wait_s`: a busy pool is a
        working pod (taking it out of the Service because it is busy would push its load onto the others). A database that does not answer raises psycopg.Error (a PoolTimeout while
        the pool is NOT at its cap too: -> 503). Never counts a PoolTimeout in `timeouts`."""
        if self.pool is not None:
            from psycopg_pool import PoolTimeout
            if self.borrowed >= self.pool_max:
                return True
            try:
                with self.pool.connection(timeout=wait_s) as conn:
                    conn.execute("SELECT 1 FROM alarms LIMIT 1")
            except PoolTimeout:
                if self.borrowed >= self.pool_max or self._pool_exhausted():
                    return True
                raise
            return True
        self.ping()
        return True

    # ------------------------------------------------------------------ query building (legacy store.py:616-637)
    @staticmethod
    def _where(f: dict[str, Any]) -> tuple[str, list[Any]]:
        clauses, values = ["ts>=%s", "ts<=%s"], [f["since"], f["until"]]
        for column in ("stream_id", "code", "priority", "pid"):
            if f.get(column) not in (None, ""):
                clauses.append(f"{column}=%s")
                values.append(f[column])
        streams = list(f.get("stream_ids") or [])
        if streams:
            clauses.append(f"stream_id IN ({','.join(['%s'] * len(streams))})")
            values.extend(streams)
        groups, codes = list(f.get("priorities") or []), list(f.get("codes") or [])
        if groups or codes:
            parts = []
            if groups:
                parts.append(f"priority IN ({','.join(['%s'] * len(groups))})")
                values.extend(groups)
            if codes:
                parts.append(f"code IN ({','.join(['%s'] * len(codes))})")
                values.extend(codes)
            clauses.append("(" + " OR ".join(parts) + ")")
        return " WHERE " + " AND ".join(clauses), values

    @staticmethod
    def _limit(limit: int) -> int | None:
        """SQLite: LIMIT -1 is no limit. PostgreSQL: LIMIT NULL."""
        return None if limit < 0 else limit

    @staticmethod
    def _legacy_row(r: tuple) -> dict[str, Any]:
        return dict(zip(LEGACY_KEYS, r))

    # ------------------------------------------------------------------ the legacy read API (ApiHandler._alarm_report calls these)
    def alarm_list(self, f: dict[str, Any], limit: int = 2000) -> list[dict[str, Any]]:
        where, values = self._where(f)
        # Unfiltered legacy results with equal ts come out in id ASC (stable sorter); with one stream_id the (stream_id, ts)
        # index is scanned backwards: id DESC. Reproduced here (inferred from SQLite 3.54 behaviour, pinned by tests).
        tie = "id DESC" if f.get("stream_id") not in (None, "") else "id ASC"
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {COLUMNS} FROM alarms{where} ORDER BY ts DESC, {tie} LIMIT %s",
                                (*values, self._limit(limit))).fetchall()
        return [self._legacy_row(r) for r in rows]

    def alarm_summary(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        where, values = self._where(f)
        sql = ("SELECT stream_id, code, pid, MIN(priority) AS priority, COUNT(*) AS count, MIN(ts) AS first_ts, MAX(ts) AS last_ts, "
               # Two branches instead of `b.pid IS NOT DISTINCT FROM a.pid`, which no index can serve: each uses alarms_last_msg.
               "CASE WHEN pid IS NULL THEN (SELECT message FROM alarms b WHERE b.stream_id=a.stream_id AND b.code=a.code AND b.pid IS NULL "
               "ORDER BY b.pid, ts DESC, id DESC LIMIT 1) "
               "ELSE (SELECT message FROM alarms b WHERE b.stream_id=a.stream_id AND b.code=a.code AND b.pid = a.pid "
               "ORDER BY ts DESC, id DESC LIMIT 1) END AS last_message "
               f"FROM alarms a{where} GROUP BY stream_id, code, pid "
               "ORDER BY priority, count DESC, stream_id, code, pid NULLS FIRST")
        keys = ("stream_id", "code", "pid", "priority", "count", "first_ts", "last_ts", "last_message")
        with self._conn() as conn:
            return [dict(zip(keys, r)) for r in conn.execute(sql, values).fetchall()]

    def alarm_timeline(self, f: dict[str, Any], bucket: float) -> list[dict[str, Any]]:
        where, values = self._where(f)
        sql = ("SELECT trunc((ts - %s) / %s)::bigint AS b, stream_id, code, MIN(priority) AS priority, COUNT(*) AS count "
               f"FROM alarms{where} GROUP BY b, stream_id, code ORDER BY b, stream_id, code")
        with self._conn() as conn:
            rows = conn.execute(sql, (f["since"], bucket, *values)).fetchall()
        return [{"t": f["since"] + row[0] * bucket, "stream_id": row[1], "code": row[2], "priority": row[3], "count": row[4]}
                for row in rows]

    def alarm_spans(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        """First and last event of every run of one input, type and PID (streamscope.history.SPAN_SQL, as the SQLite store)."""
        since, until = history.spans_window(f["since"], f["until"])
        where, values = self._where({**f, "since": since, "until": until})
        keys = ("stream_id", "code", "pid", "priority", "first_ts", "last_ts", "count")
        with self._conn() as conn:
            rows = conn.execute(history.SPAN_SQL.format(where=where, gap=history.SPAN_GAP_S), values).fetchall()
        return [dict(zip(keys, r)) for r in rows]

    def alarm_messages(self, keys: list[tuple[str, str, int | None, float]]) -> list[str]:
        """The message of the newest row of every (stream_id, code, pid, ts), in one query (streamscope.history episodes)."""
        if not keys:
            return []
        streams, codes, pids, times = (list(column) for column in zip(*keys))
        sql = ("SELECT m.message FROM unnest(%s::text[], %s::text[], %s::int[], %s::float8[]) WITH ORDINALITY "
               "AS k(stream_id, code, pid, ts, n) LEFT JOIN LATERAL (SELECT message FROM alarms a WHERE a.stream_id = k.stream_id "
               'COLLATE "C" AND a.ts = k.ts AND a.code = k.code COLLATE "C" AND a.pid IS NOT DISTINCT FROM k.pid '
               "ORDER BY a.id DESC LIMIT 1) m ON true ORDER BY k.n")
        with self._conn() as conn:
            return [r[0] or "" for r in conn.execute(sql, (streams, codes, pids, times)).fetchall()]

    def alarm_query(self, sql: str, params: list[Any]) -> list[tuple]:
        """One read for streamscope.alarm_search: `?` placeholders, rows as tuples."""
        with self._conn() as conn:
            return [tuple(r) for r in conn.execute(sql.replace("?", "%s"), params).fetchall()]

    @staticmethod
    def alarm_text_match(column: str, word: str) -> tuple[str, list[Any]]:
        """`word` at the start of a word of `column`; the search text only ever travels as a parameter."""
        from streamscope import alarm_search
        like = "%" + alarm_search.like_escape(word) + "%"
        pattern = ("(^|[^[:alnum:]])" if word[:1].isalnum() else "") + re.escape(word)
        return f"({column} ILIKE ? ESCAPE '\\' AND {column} ~* ?)", [like, pattern]

    def alarm_facets(self, since: float | None = None) -> dict[str, Any]:
        since = since or 0
        with self._conn() as conn:
            codes = conn.execute("SELECT code, MIN(priority) AS priority, COUNT(*) AS count FROM alarms WHERE ts>=%s "
                                 "GROUP BY code ORDER BY priority, code", (since,)).fetchall()
            streams = conn.execute("SELECT stream_id, COUNT(*) AS count FROM alarms WHERE ts>=%s GROUP BY stream_id "
                                   "ORDER BY stream_id", (since,)).fetchall()
            pids = conn.execute("SELECT pid, COUNT(*) AS count FROM alarms WHERE ts>=%s AND pid IS NOT NULL GROUP BY pid "
                                "ORDER BY pid", (since,)).fetchall()
            p1 = conn.execute("SELECT COUNT(*) FROM alarms WHERE priority=1 AND ts>=%s", (time.time() - 3600,)).fetchone()[0]
        return {"codes": tr101290.annotate([{"code": r[0], "priority": r[1], "count": r[2]} for r in codes]),
                "streams": [{"stream_id": r[0], "count": r[1]} for r in streams],
                "pids": [{"pid": r[0], "count": r[1]} for r in pids],
                "p1_last_hour": p1}

    def rows(self, table: str, stream_id: str | None = None, since: float | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """`GET /api/alarms` (legacy store.rows): falsy stream_id/since are no filter, ORDER BY ts DESC."""
        if table != "alarms":
            raise ValueError("invalid table")
        clauses, values = [], []
        if stream_id:
            clauses.append("stream_id=%s")
            values.append(stream_id)
        if since:
            clauses.append("ts>=%s")
            values.append(since)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        tie = "id DESC" if stream_id else "id ASC"
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {COLUMNS} FROM alarms{where} ORDER BY ts DESC, {tie} LIMIT %s",
                                (*values, self._limit(limit))).fetchall()
        return tr101290.annotate([self._legacy_row(r) for r in rows])

    # ------------------------------------------------------------------ /v1 reads
    def v1_list(self, f: dict[str, Any], limit: int, acknowledged: int | None = None, origin: str | None = None,
                before_id: int | None = None) -> list[dict[str, Any]]:
        where, values = self._where(f)
        extra = []
        if acknowledged is not None:
            extra.append("acknowledged=%s")
            values.append(acknowledged)
        if origin:
            extra.append("origin=%s")
            values.append(origin)
        if before_id is not None:
            extra.append("(ts, id) < (SELECT ts, id FROM alarms WHERE id=%s)")
            values.append(before_id)
        if extra:
            where += " AND " + " AND ".join(extra)
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {COLUMNS}, origin FROM alarms{where} ORDER BY ts DESC, id DESC LIMIT %s",
                                (*values, limit)).fetchall()
        return tr101290.annotate([{**self._legacy_row(r[:9]), "origin": r[9]} for r in rows])

    # ------------------------------------------------------------------ ingest
    def last_seq(self, key: str = INGEST_KEY) -> int:
        with self._conn() as conn:
            conn.execute("INSERT INTO ingest_state (stream, last_seq) VALUES (%s, 0) ON CONFLICT DO NOTHING", (key,))
            return conn.execute("SELECT last_seq FROM ingest_state WHERE stream=%s", (key,)).fetchone()[0]

    def set_last_seq(self, seq: int, key: str = INGEST_KEY) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO ingest_state (stream, last_seq) VALUES (%s, %s) "
                         "ON CONFLICT (stream) DO UPDATE SET last_seq=excluded.last_seq, updated=now()", (key, seq))

    def apply_batch(self, ops: list[dict[str, Any]], max_seq: int, publish_recorded: bool = False,
                    key: str = INGEST_KEY) -> ApplyResult:
        """One transaction: lock the cursor row (serialises two ingest pods), skip ops with seq <= last_seq, apply the rest in
        order, advance last_seq. Ops: {"op": "legacy"|"probe"|"sync", "seq": n, ...} produced by ingest.decode()."""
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
                    self._apply_legacy(conn, op, result, publish_recorded)
                elif kind == "probe":
                    self._apply_probe(conn, op, result, publish_recorded)
                elif kind == "sync":
                    self._apply_sync(conn, op, result, publish_recorded)
            new_last = max(last, max_seq)
            if new_last != last:
                conn.execute("UPDATE ingest_state SET last_seq=%s, updated=now() WHERE stream=%s", (new_last, key))
            result.last_seq = new_last
        return result

    def _upsert(self, conn: psycopg.Connection, row: dict[str, Any], seq: int, event_id: str | None) -> str:
        """-> 'inserted' | 'replaced' | 'noop'"""
        got = conn.execute(UPSERT_LEGACY_SQL, {**row, "seq": seq, "event_id": event_id}).fetchone()
        if got is None:
            return "noop"
        return "inserted" if got[1] else "replaced"

    def _count(self, result: ApplyResult, outcome: str) -> None:
        setattr(result, outcome, getattr(result, outcome) + 1)

    def _apply_legacy(self, conn: psycopg.Connection, op: dict[str, Any], result: ApplyResult, publish_recorded: bool) -> None:
        outcome = self._upsert(conn, op["row"], op["seq"], op["event_id"])
        self._count(result, outcome)
        if publish_recorded and outcome != "noop":
            conn.execute(INSERT_OUTBOX_SQL, recorded_event(op["row"], "legacy", self.producer))

    def _apply_probe(self, conn: psycopg.Connection, op: dict[str, Any], result: ApplyResult, publish_recorded: bool) -> None:
        got = conn.execute(INSERT_PROBE_SQL, {**op["row"], "seq": op["seq"], "event_id": op["event_id"]}).fetchone()
        if got is None:
            result.noop += 1
            return
        result.probe_inserted += 1
        if publish_recorded:
            conn.execute(INSERT_OUTBOX_SQL, recorded_event({**op["row"], "id": got[0]}, "probe", self.producer))

    def _apply_sync(self, conn: psycopg.Connection, op: dict[str, Any], result: ApplyResult, publish_recorded: bool) -> None:
        keep: list[int] = []
        for row in op["rows"]:
            keep.append(row["id"])
            outcome = self._upsert(conn, row, op["seq"], None)
            if outcome != "noop":
                result.sync_upserted += 1
                if publish_recorded:
                    conn.execute(INSERT_OUTBOX_SQL, recorded_event(row, "legacy", self.producer))
        hi = min(op["to_id"], op["upto_id"])
        if hi >= op["from_id"]:
            result.sync_deleted += conn.execute(SYNC_DELETE_SQL, {"lo": op["from_id"], "hi": hi, "floor": op["floor_ts"],
                                                                  "keep": keep}).rowcount
        if op.get("window_start_ts") is not None:
            conn.execute("INSERT INTO meta (key, value) VALUES ('window_start_ts', %s) "
                         "ON CONFLICT (key) DO UPDATE SET value=excluded.value", (repr(float(op["window_start_ts"])),))

    # ------------------------------------------------------------------ anti-entropy
    def digest(self, floor_ts: float) -> tuple[dict[int, tuple[int, int]], int]:
        """({block: (count, sum(trunc(ts*1e6)))}, max legacy id). Same arithmetic as the bridge's SQLite query."""
        with self._conn() as conn:
            rows = conn.execute(f"SELECT id/{BLOCK} AS b, count(*), sum(trunc(ts*1000000)::bigint) FROM alarms "
                                "WHERE origin='legacy' AND ts >= %s GROUP BY b", (floor_ts,)).fetchall()
            upto = conn.execute("SELECT coalesce(max(id), 0) FROM alarms WHERE origin='legacy'").fetchone()[0]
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
            total, legacy = conn.execute("SELECT count(*), count(*) FILTER (WHERE origin='legacy') FROM alarms").fetchone()
            last = conn.execute("SELECT last_seq FROM ingest_state WHERE stream=%s", (INGEST_KEY,)).fetchone()
        return {"rows": total, "legacy_rows": legacy, "last_seq": last[0] if last else 0, "meta": self.meta_all()}

    def prune(self, retention_days: float) -> int | None:
        """Hourly. Serialised by an advisory lock so every replica may run it."""
        with self._conn() as conn, conn.transaction():
            if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext('alarm-service:prune'))").fetchone()[0]:
                return None
            return conn.execute("DELETE FROM alarms WHERE ts < extract(epoch from now()) - %s * 86400",
                                (float(retention_days),)).rowcount

    # ------------------------------------------------------------------ incidents (2.7.0; the SQL is streamscope.store's)
    INCIDENT_LOCK = "alarm-service:incidents"

    def _incidents(self, work: Callable[[Any], Any]) -> Any:
        """`work(run)` in one transaction."""
        with self._conn() as conn, conn.transaction():
            return work(lambda sql, args=(): conn.execute(sql.replace("?", "%s"), args))

    def open_incidents(self) -> list[dict[str, Any]]:
        return self._incidents(lambda run: shared.incident_load(run, "WHERE state = 'open' ORDER BY started, id"))

    def save_step(self, incident: dict[str, Any]) -> dict[str, Any]:
        return self._incidents(lambda run: shared.incident_save_step(run, incident))

    def step_incidents(self, step: Callable[[list[dict[str, Any]]], tuple[list[dict[str, Any]], Any]]) -> Any:
        """One look of the writer under an advisory lock, so that only one pod writes at a time (also during a rollout).
        Returns the step's `pending`, or None when another writer holds the lock."""
        def work(run: Any) -> Any:
            if not run("SELECT pg_try_advisory_xact_lock(hashtext(?))", (f"{self.INCIDENT_LOCK}:{self.schema}",)).fetchone()[0]:
                return None
            changed, pending = step(shared.incident_load(run, "WHERE state = 'open' ORDER BY started, id"))
            for incident in changed:
                shared.incident_save_step(run, incident)
            return pending

        return self._incidents(work)

    def get_incident(self, incident_id: int) -> dict[str, Any] | None:
        found = self._incidents(lambda run: shared.incident_load(run, "WHERE id = ?", (incident_id,)))
        return found[0] if found else None

    def list_incidents(self, state: str, limit: int) -> list[dict[str, Any]]:
        return self._incidents(lambda run: shared.incident_list(run, state, limit))

    def open_incident_count(self) -> int:
        return self._incidents(lambda run: run("SELECT COUNT(*) FROM incidents WHERE state = 'open'").fetchone()[0])

    def change_incident(self, incident_id: int, change: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any] | None:
        return self._incidents(lambda run: shared.incident_change(run, incident_id, change, " FOR UPDATE"))

    def prune_incidents(self, now: float | None = None) -> int:
        return self._incidents(lambda run: shared.incident_prune(run, time.time() if now is None else now))

    # ------------------------------------------------------------------ report counts (cycle 22)
    def alarm_counts(self, sources: list[str] | None, start: float, end: float, retention_days: float, with_reasons: bool = False,
                     now: float | None = None) -> dict[str, Any]:
        from . import counts as C
        with self._conn() as conn:
            rows = C.counts(conn, sources, start, end, time.time() if now is None else now, retention_days)
            reasons = C.reasons(conn, sources, start, end) if with_reasons else None
        return {"rows": rows, **({"reasons": reasons} if reasons is not None else {})}

    def refresh_counts(self, now: float, retention_days: float, counts_retention_days: float) -> dict[str, Any]:
        from . import counts as C
        with self._conn() as conn:
            return C.refresh(conn, now, retention_days, counts_retention_days)

    # ------------------------------------------------------------------ ack / purge (service-only /v1)
    def ack(self, *, ids: list[int] | None = None, filters: dict[str, Any] | None = None, by: str | None = None,
            acknowledged: bool = True) -> int:
        """Set (or clear) the service-owned flag. Only rows whose flag differs count. The event goes to the outbox atomically."""
        flag = 1 if acknowledged else 0
        action = "ack" if acknowledged else "unack"
        who = by if acknowledged else None
        set_sql = ("UPDATE alarms SET acknowledged=%s, acked_at=now(), acked_by=%s::text" if acknowledged
                   else "UPDATE alarms SET acknowledged=%s, acked_at=NULL, acked_by=%s::text")
        with self._conn() as conn, conn.transaction():
            if ids is not None:
                count = conn.execute(set_sql + " WHERE id = ANY(%s::bigint[]) AND acknowledged<>%s", (flag, who, ids, flag)).rowcount
                event = acked_event(action, count, by, self.producer, ids=ids)
            else:
                where, values = self._where(filters or {})
                count = conn.execute(f"{set_sql}{where} AND acknowledged<>%s", (flag, who, *values, flag)).rowcount
                event = acked_event(action, count, by, self.producer,
                                    filt={k: v for k, v in (filters or {}).items() if v not in (None, "", [])})
            conn.execute(INSERT_OUTBOX_SQL, event)
        return count

    def purge_native(self, stream_id: str | None = None, before_ts: float | None = None) -> int:
        """Deletes probe-origin rows only. Legacy rows mirror legacy-core (anti-entropy would restore them)."""
        clauses, values = ["origin='probe'"], []
        if stream_id:
            clauses.append("stream_id=%s")
            values.append(stream_id)
        if before_ts is not None:
            clauses.append("ts<%s")
            values.append(before_ts)
        with self._conn() as conn:
            return conn.execute("DELETE FROM alarms WHERE " + " AND ".join(clauses), values).rowcount

    # ------------------------------------------------------------------ outbox
    def outbox_count(self) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT count(*) FROM outbox").fetchone()[0]

    def outbox_run(self, publish: Callable[[str, str, str], None], limit: int = 100) -> tuple[int, Exception | None]:
        sent, error = 0, None
        with self._conn() as conn, conn.transaction():
            rows = conn.execute("SELECT id, subject, msg_id, payload FROM outbox ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED",
                                (limit,)).fetchall()
            for row_id, subject, msg_id, payload in rows:
                try:
                    publish(subject, msg_id, payload)
                except Exception as exc:
                    conn.execute("UPDATE outbox SET attempts=attempts+1 WHERE id=%s", (row_id,))
                    error = exc
                    break
                conn.execute("DELETE FROM outbox WHERE id=%s", (row_id,))
                sent += 1
        return sent, error
