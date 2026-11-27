"""1.2.0 (cycle 9): the ts-tail mode for `metrics`, `pid_metrics` and `srt_metrics` (design docs/design/cycle9-metrics-service.md 3.2, 3.3).

These tables have no usable rowid: legacy never deletes by id, VACUUM may renumber rowids, and `pid_metrics` has several rows per instant.
They are tailed BY `ts` PER STREAM instead: `WHERE stream_id=? AND ts > cursor[stream] ORDER BY ts`. The alarms/scte35 tailer (tailer.py)
is untouched; this module shares only its connection helper (read-only, one short read transaction per pass, closed before publishing).

One process handles the three tables (BRIDGE_TABLES=metrics,pid_metrics,srt_metrics); each table has its own KV key (the table name) and
its own CAS. Subjects (stream TELEMETRY): si.v1.telemetry.{sample,pid,srt}.<stream token> and si.v1.telemetry.sync.
`srt_metrics` rows are published on EVERY change of a row (state upsert), because legacy updates the open minute in place.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import TS_TABLES, Config
from .envelopes import Message, dumps
from .log import log
from .metrics import Metrics
from .state import RevisionConflict, StateStore, TsState
from .tailer import Publisher, connect_ro

NETWORK_COLUMNS = ("iat_jitter_ms", "iat_max_ms", "df_ms", "mlr_pps", "loss_ts_packets", "pcr_oj_ms", "pcr_ac_ns", "pcr_drift_ppm",
                   "rtp_jitter_ms", "receiver_lag_ms", "sample_interval_s", "socket_drops", "socket_drops_total", "telemetry_drops",
                   "receiver_cpu_percent", "receiver_rss_bytes")        # Store.NETWORK_COLUMNS
METRICS_COLUMNS = ("ts", "stream_id", "bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss",
                   "pcr_interval_max_ms") + NETWORK_COLUMNS            # `SELECT *` order of the metrics table
SRT_COLUMNS = ("ts", "stream_id", "samples", "rtt_sum", "rtt_n", "rtt_min", "rtt_max", "buffer_sum", "latency_sum", "rate_sum",
               "packets_unique", "packets_lost", "packets_dropped", "packets_retransmitted", "packets_belated")
PID_COLUMNS = ("ts", "stream_id", "pid", "bitrate")
COLUMNS = {"metrics": METRICS_COLUMNS, "pid_metrics": PID_COLUMNS, "srt_metrics": SRT_COLUMNS}
KIND = {"metrics": "sample", "pid_metrics": "pid", "srt_metrics": "srt"}
SCHEMA = {"sample": "si.telemetry.sample", "pid": "si.telemetry.pid", "srt": "si.telemetry.srt"}
MSG_PREFIX = "legacy-core"
SYNC_SUBJECT = "si.v1.telemetry.sync"
SYNC_SCHEMA = "si.telemetry.sync"
HASH_MOD = 1_000_000_007
HOUR = 3600
SRT_FINAL_AFTER_S = 120          # an srt minute older than this can no longer change (points carry the current time)
_BAD_TOKEN = re.compile(r"[\s.*>]")


def token(stream_id: str) -> str:
    """Subject token of a source id (cycle 11 forbids '.', '*', '>' and whitespace); anything else is carried under `_`."""
    return "_" if not stream_id or _BAD_TOKEN.search(stream_id) else stream_id


def subject_for(table: str, stream_id: str) -> str:
    return f"si.v1.telemetry.{KIND[table]}.{token(stream_id)}"


# ---------------------------------------------------------------------- envelopes (pure)
def _envelope(table: str, ts: float, stream_id: str, msg_id: str, data: dict[str, Any], producer: str) -> Message:
    env = {"schema": SCHEMA[KIND[table]], "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, msg_id)), "ts": ts, "source_id": stream_id,
           "producer": producer, "data": data}
    return Message(subject_for(table, stream_id), msg_id, dumps(env))


def sample_message(row: tuple, producer: str, bridged_at: float) -> Message:
    cols = dict(zip(METRICS_COLUMNS, row))
    stream_id, ts = cols.pop("stream_id"), cols["ts"]
    data = {"origin": "legacy", "shadow": False, "active": True, "row": cols, "bridged_at": bridged_at}
    return _envelope("metrics", ts, stream_id, f"{MSG_PREFIX}/metrics/{stream_id}/{ts!r}", data, producer)


def pid_message(stream_id: str, ts: float, rates: dict[str, float], producer: str, bridged_at: float) -> Message:
    data = {"origin": "legacy", "shadow": False, "active": True, "ts": ts, "rates": rates, "bridged_at": bridged_at}
    return _envelope("pid_metrics", ts, stream_id, f"{MSG_PREFIX}/pid/{stream_id}/{ts!r}", data, producer)


def srt_message(row: tuple, producer: str, bridged_at: float) -> Message:
    cols = dict(zip(SRT_COLUMNS, row))
    stream_id, ts = cols.pop("stream_id"), cols["ts"]
    data = {"origin": "legacy", "shadow": False, **cols, "bridged_at": bridged_at}
    return _envelope("srt_metrics", ts, stream_id, f"{MSG_PREFIX}/srt/{stream_id}/{ts!r}/{cols['samples']}", data, producer)


def row_payload(table: str, row: tuple) -> list:
    """A row as carried inside a sync message: the table's columns without stream_id (it is in the message)."""
    cols = COLUMNS[table]
    return [v for c, v in zip(cols, row) if c != "stream_id"]


def sync_message(table: str, stream_id: str, from_ts: float, to_ts: float, rows: list[list], request_id: str, part: int, parts: int,
                 window_start_ts: float, producer: str, now: float) -> Message:
    data = {"origin": "legacy", "table": table, "stream_id": stream_id, "from_ts": from_ts, "to_ts": to_ts, "request_id": request_id,
            "part": part, "parts": parts, "window_start_ts": window_start_ts, "rows": rows}
    env = {"schema": SYNC_SCHEMA, "v": 1, "id": str(uuid.uuid4()), "ts": now, "source_id": "legacy-core", "producer": producer, "data": data}
    return Message(SYNC_SUBJECT, f"{MSG_PREFIX}/{table}/sync/{request_id}/{stream_id}/{from_ts!r}/{part}", dumps(env))


# ---------------------------------------------------------------------- resync requests (service -> bridge, core request-reply)
@dataclass(frozen=True)
class TsResync:
    request_id: str
    table: str
    floor_ts: float
    upto_ts: float
    streams: tuple[str, ...] | None
    digest: dict[tuple[str, int], tuple[int, int]]       # (stream, hour) -> (count, sum)


def parse_ts_request(raw: bytes, tables: tuple[str, ...]) -> TsResync:
    """Strict validation (schema api/events/resync.ts.request.schema.json). ValueError on anything malformed."""
    try:
        d = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"bad JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise ValueError("request must be an object")
    rid = d.get("request_id")
    if not isinstance(rid, str) or not rid or len(rid) > 128 or "/" in rid or " " in rid:
        raise ValueError("request_id must be a short string without '/' or spaces")
    if d.get("table") not in tables:
        raise ValueError(f"table must be one of {', '.join(tables)}")
    for name in ("floor_ts", "upto_ts"):
        if not isinstance(d.get(name), (int, float)) or isinstance(d.get(name), bool):
            raise ValueError(f"{name} must be a number")
    streams = d.get("streams")
    if streams is not None and not (isinstance(streams, list) and len(streams) <= 1000 and all(isinstance(s, str) and s for s in streams)):
        raise ValueError("streams must be null or a list of ids")
    digest = d.get("digest")
    if not isinstance(digest, list):
        raise ValueError("digest must be a list")
    parsed: dict[tuple[str, int], tuple[int, int]] = {}
    for entry in digest:
        if not (isinstance(entry, list) and len(entry) == 4 and isinstance(entry[0], str) and all(type(v) is int for v in entry[1:])):
            raise ValueError("digest entries must be [stream_id, hour, count, sum]")
        parsed[(entry[0], entry[1])] = (entry[2], entry[3])
    return TsResync(rid, d["table"], float(d["floor_ts"]), float(d["upto_ts"]), tuple(streams) if streams is not None else None, parsed)


class TsResyncQueue:
    """All pending requests (at most 64, oldest dropped), taken together by the next pass."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: deque[TsResync] = deque(maxlen=64)

    def put(self, request: TsResync) -> None:
        with self.lock:
            if all(p.request_id != request.request_id for p in self.pending):
                self.pending.append(request)

    def take(self) -> list[TsResync]:
        with self.lock:
            out = list(self.pending)
            self.pending.clear()
            return out


def ts_reply_for(raw: bytes, queue: TsResyncQueue, tables: tuple[str, ...], windows: Callable[[str], float]) -> bytes:
    try:
        request = parse_ts_request(raw, tables)
    except ValueError as exc:
        return json.dumps({"accepted": False, "error": str(exc)[:200]}).encode()
    queue.put(request)
    return json.dumps({"accepted": True, "window_start_ts": windows(request.table)}).encode()


# ---------------------------------------------------------------------- SQLite reads (inside a read transaction)
def list_streams(conn: sqlite3.Connection, table: str) -> list[str]:
    """Loose index scan: one index probe per stream instead of reading the table (0.6 ms for 13 streams, measured)."""
    rows = conn.execute(
        f"WITH RECURSIVE s(sid) AS (SELECT min(stream_id) FROM {table} UNION ALL "
        f"SELECT (SELECT min(stream_id) FROM {table} WHERE stream_id > s.sid) FROM s WHERE sid IS NOT NULL) "
        "SELECT sid FROM s WHERE sid IS NOT NULL").fetchall()
    return [r[0] for r in rows]


def digest(conn: sqlite3.Connection, table: str, floor_ts: float, upto_ts: float, streams: tuple[str, ...] | None
           ) -> dict[tuple[str, int], tuple[int, int]]:
    """Per (stream, hour): (count, sum) of a hash of the row keys. PostgreSQL computes the same with trunc()/floor(); both truncate toward zero.
    `DISTINCT` keeps a duplicate legacy key from making the comparison fail forever."""
    h = f"(CAST(ts*1000000 AS INTEGER) % {HASH_MOD})"
    where, params = "ts >= ? AND ts < ?", [floor_ts, upto_ts]
    if streams is not None:
        where += f" AND stream_id IN ({','.join('?' * len(streams))})"
        params += list(streams)
    if table == "metrics":
        sql = (f"SELECT stream_id, CAST(ts/{HOUR} AS INTEGER), count(DISTINCT ts), sum(DISTINCT {h}) FROM metrics WHERE {where} GROUP BY 1, 2")
    elif table == "pid_metrics":
        sql = (f"SELECT stream_id, hh, count(*), sum(v) FROM (SELECT DISTINCT stream_id, ts, pid, CAST(ts/{HOUR} AS INTEGER) AS hh, "
               f"{h} * 16384 + (pid % 16384) AS v FROM pid_metrics WHERE {where}) GROUP BY 1, 2")
    else:
        sql = (f"SELECT stream_id, CAST(ts/{HOUR} AS INTEGER), count(*), sum({h} + samples) FROM srt_metrics WHERE {where} GROUP BY 1, 2")
    return {(s, int(hr)): (int(c), int(v)) for s, hr, c, v in conn.execute(sql, params).fetchall()}


def block_rows(conn: sqlite3.Connection, table: str, stream_id: str, lo: float, hi: float) -> list[tuple]:
    cols = ", ".join(COLUMNS[table])
    order = "ts, rowid" if table == "pid_metrics" else "ts"
    return conn.execute(f"SELECT {cols} FROM {table} WHERE stream_id=? AND ts >= ? AND ts < ? ORDER BY {order}", (stream_id, lo, hi)).fetchall()


# ---------------------------------------------------------------------- the pass
@dataclass
class TsPlan:
    tail: list[Message] = field(default_factory=list)
    syncs: list[Message] = field(default_factory=list)
    states: dict[str, TsState] = field(default_factory=dict)       # tables whose state changed
    rows_read: int = 0
    sample_rows: int = 0
    newest_sample_ts: float = 0.0
    read_seconds: float = 0.0
    mismatched: int = 0
    request_ids: list[str] = field(default_factory=list)


@dataclass
class TsTable:
    name: str
    store: StateStore
    state: TsState | None = None
    revision: int = 0
    seen: dict[tuple[str, float], int] = field(default_factory=dict)       # srt_metrics: (stream, ts) -> samples already published


class TsBridge:
    """Pass loop for the ts tables: read (SQLite, one transaction) -> publish and await every PubAck -> write each changed cursor (KV, CAS)."""

    def __init__(self, cfg: Config, io: Publisher, stores: dict[str, StateStore], resyncs: TsResyncQueue, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time, exit_fn: Callable[[int], Any] | None = None) -> None:
        import os
        for t in cfg.tables:
            if t not in TS_TABLES:
                raise ValueError(f"{t} is not a ts-tail table")
        self.cfg, self.io, self.resyncs = cfg, io, resyncs
        self.tables = {t: TsTable(t, stores[t]) for t in cfg.tables}
        self.metrics = metrics or Metrics("bridge_")
        self.clock = clock
        self.exit_fn = exit_fn or os._exit
        self.producer = f"legacy-bridge@{cfg.version}"
        self.last_pass_at = 0.0
        self.last_ok_at = 0.0
        self.last_error: str | None = None
        self.published_total = self.sync_published_total = 0
        self.lag_s = 0.0
        self.db_down = False
        self.started_at = clock()
        self.last_mismatched = 0

    # ------------------------------------------------------------------ state
    def window_start_ts(self, table: str) -> float:
        st = self.tables[table].state
        return st.window_start_ts if st else 0.0

    def ensure_states(self) -> None:
        missing = [t for t in self.tables.values() if t.state is None]
        if not missing:
            return
        conn = None
        for t in missing:
            loaded = t.store.load()
            if loaded is None:
                if conn is None:
                    conn = connect_ro(self.cfg.db, self.cfg.busy_timeout_ms)
                initial = self._initial_state(conn, t.name)
                try:
                    t.revision = t.store.create(initial)
                except RevisionConflict:
                    loaded = t.store.load()
                else:
                    t.state = initial
                    log("bridge.first_start", table=t.name, window_start_ts=initial.window_start_ts, streams=len(initial.cursors))
                    continue
            t.state, t.revision = loaded
            log("bridge.resume", table=t.name, window_start_ts=t.state.window_start_ts, streams=len(t.state.cursors))
        if conn is not None:
            conn.close()

    def _initial_state(self, conn: sqlite3.Connection, table: str) -> TsState:
        """First start: no backfill. window_start_ts = now; the cursor of each existing stream is its newest ts (srt_metrics: none, the
        window floor is minute-aligned)."""
        cursors: dict[str, float] = {}
        conn.execute("BEGIN")
        try:
            if table != "srt_metrics":
                for sid in list_streams(conn, table):
                    row = conn.execute(f"SELECT max(ts) FROM {table} WHERE stream_id=?", (sid,)).fetchone()
                    if row and row[0] is not None:
                        cursors[sid] = float(row[0])
        finally:
            conn.execute("COMMIT")
        return TsState(self.clock(), cursors)

    # ------------------------------------------------------------------ reading
    def _tail_metrics(self, conn: sqlite3.Connection, t: TsTable, plan: TsPlan, now: float) -> None:
        st = t.state
        assert st is not None
        cols, cursors = ", ".join(METRICS_COLUMNS), dict(st.cursors)
        for sid in list_streams(conn, "metrics"):
            cursor = cursors.get(sid, st.window_start_ts)
            rows = conn.execute(f"SELECT {cols} FROM metrics WHERE stream_id=? AND ts > ? ORDER BY ts LIMIT ?",
                                (sid, cursor, self.cfg.ts_stream_limit)).fetchall()
            if not rows:
                continue
            plan.rows_read += len(rows)
            cursors[sid] = float(rows[-1][0])
            for r in rows:
                if float(r[0]) >= st.window_start_ts:
                    plan.tail.append(sample_message(r, self.producer, now))
                    plan.sample_rows += 1
                    plan.newest_sample_ts = max(plan.newest_sample_ts, float(r[0]))
        if cursors != st.cursors:
            plan.states["metrics"] = TsState(st.window_start_ts, cursors)

    def _tail_pid(self, conn: sqlite3.Connection, t: TsTable, plan: TsPlan, now: float) -> None:
        st = t.state
        assert st is not None
        limit, cursors = self.cfg.ts_stream_limit, dict(st.cursors)
        for sid in list_streams(conn, "pid_metrics"):
            cursor = cursors.get(sid, st.window_start_ts)
            rows = conn.execute("SELECT ts, pid, bitrate FROM pid_metrics WHERE stream_id=? AND ts > ? ORDER BY ts, rowid LIMIT ?",
                                (sid, cursor, limit)).fetchall()
            if not rows:
                continue
            if len(rows) == limit and rows[0][0] != rows[-1][0]:
                last = rows[-1][0]                      # a ts group may be cut by the limit: leave it for the next pass
                while rows and rows[-1][0] == last:
                    rows.pop()
            plan.rows_read += len(rows)
            cursors[sid] = float(rows[-1][0])
            groups: dict[float, dict[str, float]] = {}
            for ts, pid, bitrate in rows:
                groups.setdefault(float(ts), {})[str(pid)] = bitrate
            for ts, rates in groups.items():
                if ts >= st.window_start_ts:
                    plan.tail.append(pid_message(sid, ts, rates, self.producer, now))
        if cursors != st.cursors:
            plan.states["pid_metrics"] = TsState(st.window_start_ts, cursors)

    def _tail_srt(self, conn: sqlite3.Connection, t: TsTable, plan: TsPlan, now: float) -> None:
        st = t.state
        assert st is not None
        cols, cursors = ", ".join(SRT_COLUMNS), dict(st.cursors)
        window_floor = int(st.window_start_ts // 60) * 60
        closed = int((now - SRT_FINAL_AFTER_S) // 60) * 60
        for sid in list_streams(conn, "srt_metrics"):
            floor = max(cursors.get(sid, 0.0), float(window_floor))
            rows = conn.execute(f"SELECT {cols} FROM srt_metrics WHERE stream_id=? AND ts >= ? ORDER BY ts", (sid, floor)).fetchall()
            plan.rows_read += len(rows)
            cursor = cursors.get(sid, 0.0)
            for r in rows:
                key = (sid, float(r[0]))
                if t.seen.get(key) != r[2]:
                    plan.tail.append(srt_message(r, self.producer, now))
                    t.seen[key] = r[2]
                if r[0] < closed:
                    cursor = max(cursor, float(r[0]) + 60)
            if cursor != cursors.get(sid, 0.0):
                cursors[sid] = cursor
        for key in [k for k in t.seen if k[1] < max(cursors.get(k[0], 0.0), float(window_floor))]:
            del t.seen[key]
        if cursors != st.cursors:
            plan.states["srt_metrics"] = TsState(st.window_start_ts, cursors)

    # ------------------------------------------------------------------ anti-entropy
    def _sync_messages(self, conn: sqlite3.Connection, request: TsResync, plan: TsPlan, now: float) -> int:
        t = self.tables[request.table]
        assert t.state is not None
        window = t.state.window_start_ts
        floor = max(request.floor_ts, window)
        local = digest(conn, request.table, floor, request.upto_ts, request.streams)
        remote = {k: v for k, v in request.digest.items() if (request.streams is None or k[0] in request.streams)}
        zero = (0, 0)
        bad = sorted(k for k in set(local) | set(remote) if local.get(k, zero) != remote.get(k, zero))
        for sid, hour in bad:
            lo, hi = max(float(hour * HOUR), floor), min(float((hour + 1) * HOUR), request.upto_ts)
            if lo >= hi:
                continue
            rows = [row_payload(request.table, r) for r in block_rows(conn, request.table, sid, lo, hi)]
            for msg in self._split(request, sid, lo, hi, rows, window, now):
                plan.syncs.append(msg)
        return len(bad)

    def _split(self, request: TsResync, sid: str, lo: float, hi: float, rows: list[list], window: float, now: float) -> list[Message]:
        """Parts of at most max_sync_bytes; part 1 carries the delete of the range on the consumer side."""
        chunks = [rows]
        while True:
            msgs = [sync_message(request.table, sid, lo, hi, c, request.request_id, i + 1, len(chunks), window, self.producer, now)
                    for i, c in enumerate(chunks)]
            big = [i for i, m in enumerate(msgs) if len(m.payload) > self.cfg.max_sync_bytes and len(chunks[i]) > 1]
            if not big:
                return msgs
            nxt: list[list[list]] = []
            for i, c in enumerate(chunks):
                if i in big:
                    mid = len(c) // 2
                    nxt += [c[:mid], c[mid:]]
                else:
                    nxt.append(c)
            chunks = nxt

    def read_pass(self, requests: list[TsResync]) -> TsPlan:
        started = time.monotonic()
        plan = TsPlan()
        now = self.clock()
        conn = connect_ro(self.cfg.db, self.cfg.busy_timeout_ms)
        try:
            conn.execute("BEGIN")
            try:
                for name, t in self.tables.items():
                    {"metrics": self._tail_metrics, "pid_metrics": self._tail_pid, "srt_metrics": self._tail_srt}[name](conn, t, plan, now)
                for request in requests:
                    plan.mismatched += self._sync_messages(conn, request, plan, now)
                    plan.request_ids.append(request.request_id)
            finally:
                conn.execute("COMMIT")
        finally:
            conn.close()
        plan.read_seconds = time.monotonic() - started
        return plan

    # ------------------------------------------------------------------ one pass
    def run_pass(self) -> int:
        """Returns the number of messages published. Never raises for legacy/NATS trouble (recorded, retried next pass)."""
        self.last_pass_at = self.clock()
        requests: list[TsResync] = []
        try:
            self.ensure_states()
            requests = self.resyncs.take()
            plan = self.read_pass(requests)
        except sqlite3.Error as exc:
            self.db_down = True
            self._requeue(requests)
            self._fail("legacy.db_unavailable", exc)
            return 0
        except Exception as exc:                  # KV unreachable (NATS down): retry next pass
            self._requeue(requests)
            self._fail("bridge.state_unavailable", exc)
            return 0
        self.db_down = False
        self.metrics.observe("read_txn_seconds", plan.read_seconds)
        messages = plan.tail + plan.syncs
        try:
            if messages:
                self.io.publish(messages)
        except Exception as exc:
            self._requeue(requests)
            for t in self.tables.values():
                if t.name == "srt_metrics":
                    t.seen.clear()            # republished next pass (the Msg-Id deduplicates)
            self._fail("bridge.publish_failed", exc)
            return 0
        if self.cfg.test_exit_after_publish and messages:
            log("bridge.test_exit_after_publish", level="warning")
            self.exit_fn(137)                    # fault injection: acks received, cursors not written
        for name, state in plan.states.items():
            t = self.tables[name]
            try:
                t.revision = t.store.update(state, t.revision)
            except RevisionConflict as exc:
                log("bridge.revision_conflict", level="error", table=name, error=str(exc))
                self.exit_fn(1)
                raise
            except Exception as exc:
                self._fail("bridge.state_write_failed", exc)
                if name == "srt_metrics":
                    t.seen.clear()
                continue                         # re-published next pass; deduplicated by Nats-Msg-Id and by the writer
            t.state = state
        self.published_total += len(plan.tail)
        self.sync_published_total += len(plan.syncs)
        self.metrics.inc("published_total", len(plan.tail))
        self.metrics.inc("sync_published_total", len(plan.syncs))
        if plan.request_ids:
            self.last_mismatched = plan.mismatched
            log("bridge.resync_done", request_ids=plan.request_ids, mismatched_blocks=plan.mismatched, messages=len(plan.syncs))
        self.lag_s = max(0.0, self.clock() - plan.newest_sample_ts) if plan.newest_sample_ts else 0.0
        self.metrics.set("lag_seconds", self.lag_s)
        self.last_ok_at, self.last_error = self.clock(), None
        return len(messages)

    def _requeue(self, requests: list[TsResync]) -> None:
        for r in requests:
            self.resyncs.put(r)

    def _fail(self, event: str, exc: BaseException) -> None:
        self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        self.metrics.inc("pass_errors_total")
        self.lag_s = max(self.lag_s, self.clock() - (self.last_ok_at or self.started_at))
        self.metrics.set("lag_seconds", self.lag_s)
        log(event, level="warning", error=self.last_error)

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.run_pass()
            stop.wait(2.0 if self.db_down else self.cfg.poll_s)

    def status(self) -> dict[str, Any]:
        tables = {n: {"window_start_ts": t.state.window_start_ts if t.state else None, "streams": len(t.state.cursors) if t.state else 0}
                  for n, t in self.tables.items()}
        return {"mode": "ts", "tables": tables, "lag_s": round(self.lag_s, 3), "last_pass_at": self.last_pass_at or None,
                "published_total": self.published_total, "sync_published_total": self.sync_published_total,
                "last_error": self.last_error, "version": self.cfg.version}
