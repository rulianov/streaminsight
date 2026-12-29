"""Write side: one transaction per batch that applies decoded telemetry ops and advances `ingest_state.last_seq` (design 2.3).

`SELECT ... FOR UPDATE` on the cursor row serialises two writers (a rollout). Rows are staged through a session temp table with COPY and
inserted `ON CONFLICT DO NOTHING`. SRT minutes of probe sources are accumulated in Python exactly like `Store.srt_metric` (float addition is
not associative, so the open minute row is kept in memory and upserted whole); memory is only updated after COMMIT.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import psycopg
from streamscope import link_loss

from . import schema as S
from .config import ORIGIN_LEGACY, ORIGIN_PROBE
from .log import log

# ses_flags: report input only; link_loss.COLUMNS: where errors came from (2.8.0). Neither is a legacy column.
RAW_COLS = ("source_key", "ts", "origin") + S.ROW_COLUMNS + ("ses_flags",) + link_loss.COLUMNS
NO_LINK = (None,) * len(link_loss.COLUMNS)
REPORT_LAG_S = 90.0             # the report rollup's lag: older quarter hours may already be rolled up (`report_dirty`)
QUARTER_S = 900
SRT_VALUE_COLS = S.SRT_COLUMNS                                   # samples .. packets_belated
SRT_ALL = ("source_key", "ts") + SRT_VALUE_COLS + ("origin", "last_t")
PACKET_KEYS = ("packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated")
HANDOVER_OVERLAP_S = 0.5


class BadRow(ValueError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def _num(value: Any, name: str, nullable: bool) -> float | None:
    if value is None:
        if nullable:
            return None
        raise BadRow("null_required", name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadRow("bad_type", name)
    value = float(value)
    if math.isnan(value):                 # SQLite binds NaN as NULL (cycle 8)
        if nullable:
            return None
        raise BadRow("null_required", name)
    return value


def _int(value: Any, name: str) -> int:
    if value is None:
        raise BadRow("null_required", name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadRow("bad_type", name)
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise BadRow("bad_type", name)
        value = int(value)
    if not -(2 ** 63) <= value < 2 ** 63:
        raise BadRow("bad_value", name)
    return value


def sample_values(row: dict[str, Any]) -> tuple:
    """A `row` of a sample message into the column values after (source_key, ts, origin); BadRow when legacy's insert would have failed."""
    out: list[Any] = []
    for col in S.ROW_COLUMNS:
        if col in S.FIXED_INT:
            out.append(_int(row.get(col), col))
        else:
            out.append(_num(row.get(col), col, nullable=col not in S.REQUIRED))
    return tuple(out)


def ses_flags(row: dict[str, Any]) -> int | None:
    """The per-second flags of a probe 2.2.0 sample; None (not measured) when absent or unusable. Never rejects a row."""
    value = row.get("ses_flags")
    return value if type(value) is int and 0 <= value < 2 ** 31 else None


# ---------------------------------------------------------------------- SRT minute accumulation (Store.srt_metric, in Python)
def srt_point(point: dict[str, Any]) -> tuple[int, dict[str, Any], float] | None:
    """(stamp, the values of the row this point would INSERT, point t), or None when srt_metric returns early."""
    if not point.get("connected") or point.get("stale"):
        return None
    t = point["t"]
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t):
        raise BadRow("bad_value", "srt.t")
    rtt = point.get("rtt_ms")
    stamp = int(t // 60) * 60
    packets = [point.get(k, 0) for k in PACKET_KEYS]
    vals = {"samples": 1, "rtt_sum": float(rtt or 0), "rtt_n": int(rtt is not None), "rtt_min": rtt, "rtt_max": rtt,
            "buffer_sum": float(point.get("buffer_ms") or 0), "latency_sum": float(point.get("latency_ms") or 0),
            "rate_sum": float(point.get("rate_mbps") or 0)}
    for k, v in zip(("packets_unique", "packets_lost", "packets_dropped", "packets_retransmitted", "packets_belated"), packets):
        vals[k] = _int(v, k)
    if rtt is not None:
        vals["rtt_min"] = vals["rtt_max"] = float(rtt)
    return stamp, vals, float(t)


def srt_apply(state: dict[str, Any] | None, vals: dict[str, Any], t: float) -> dict[str, Any]:
    """INSERT when there is no row, else the ON CONFLICT DO UPDATE of Store.srt_metric, in the same arithmetic and order."""
    if state is None:
        return {**vals, "last_t": t}
    new = dict(state)
    new["samples"] = state["samples"] + 1
    new["rtt_sum"] = state["rtt_sum"] + vals["rtt_sum"]
    new["rtt_n"] = state["rtt_n"] + vals["rtt_n"]
    for col, fn in (("rtt_min", min), ("rtt_max", max)):
        a, b = state[col], vals[col]
        new[col] = b if a is None else a if b is None else fn(a, b)
    for col in ("buffer_sum", "latency_sum", "rate_sum", "packets_unique", "packets_lost", "packets_dropped", "packets_retransmitted", "packets_belated"):
        new[col] = state[col] + vals[col]
    new["last_t"] = t
    return new


@dataclass
class ApplyResult:
    last_seq: int = 0
    samples: int = 0
    samples_conflict: int = 0
    pid_rows: int = 0
    srt_upserts: int = 0
    sync_rows: int = 0
    sync_deleted: int = 0
    shadow: int = 0
    inactive: int = 0
    stale: int = 0
    handover_overlap: int = 0
    redelivered: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    srt_guarded: int = 0
    applied_ts: list[float] = field(default_factory=list)        # ts of the legacy/probe samples stored (lag metric)

    def reject(self, reason: str, n: int = 1) -> None:
        self.rejected[reason] = self.rejected.get(reason, 0) + n


class Applier:
    def __init__(self, store: Any, partitions: Any, clock: Callable[[], float] = time.time, sync_commit: str | None = None) -> None:
        self.store, self.partitions, self.clock = store, partitions, clock
        if sync_commit is not None and sync_commit not in ("off", "local", "on"):
            raise ValueError("sync_commit must be off, local or on")
        self.sync_commit = sync_commit              # synchronous_commit of THIS session only (1.1.1): the cursor commits with the rows, so a lost commit is replayed
        self.conn: psycopg.Connection | None = None
        self.sources: dict[str, dict[str, Any]] = {}          # id -> {"key", "origin", "ts", "boot"} (committed state)
        self.srt_open: dict[tuple[int, int], dict[str, Any]] = {}
        self.lock = threading.Lock()
        self._window = (0.0, {})

    # ------------------------------------------------------------------ connection and source cache
    def _conn(self) -> psycopg.Connection:
        if self.conn is None or self.conn.closed or self.conn.broken:
            self.conn = self.store.connect()
            if self.sync_commit is not None:
                self.conn.execute(f"SET synchronous_commit = {self.sync_commit}")      # a validated literal; session level, the connection is closed on reset()
            self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS stage_samples (LIKE samples_1s INCLUDING DEFAULTS)")
            self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS stage_pid (LIKE pid_1m INCLUDING DEFAULTS)")
            self.sources = {}
            self.srt_open = {}
            self._load_sources(self.conn)
        return self.conn

    def reset(self) -> None:
        """After a database error: forget the connection and every cache."""
        if self.conn is not None:
            release = getattr(self.store, "release", None)
            try:
                if release is not None:
                    release(self.conn)             # pooled mode: the session goes back to the capped pool (closed)
                else:
                    self.conn.close()
            except Exception:
                pass
        self.conn = None

    def _load_sources(self, conn: psycopg.Connection) -> None:
        for sid, key, origin, ts, boot in conn.execute("SELECT source_id, source_key, record_origin, record_ts, last_boot FROM sources").fetchall():
            self.sources[sid] = {"key": key, "origin": origin, "ts": ts, "boot": boot}
        now = self.clock()
        for row in conn.execute(f"SELECT {', '.join(SRT_ALL)} FROM srt_1m WHERE ts >= %s", (now - 600,)).fetchall():
            d = dict(zip(SRT_ALL, row))
            self.srt_open[(d["source_key"], int(d["ts"]))] = {c: d[c] for c in SRT_VALUE_COLS + ("last_t",)}

    def ensure_sources(self, conn: psycopg.Connection, ids: set[str], now: float) -> None:
        new = [i for i in ids if i not in self.sources]
        if not new:
            return
        new.sort()
        conn.execute("INSERT INTO sources (source_id, first_seen) SELECT x, %s FROM unnest(%s::text[]) AS x ON CONFLICT (source_id) DO NOTHING", (now, new))       # one statement, not one per source
        rows = conn.execute("SELECT source_id, source_key, record_origin, record_ts, last_boot FROM sources WHERE source_id = ANY(%s)", (new,)).fetchall()
        for sid, key, origin, ts, boot in rows:
            self.sources[sid] = {"key": key, "origin": origin, "ts": ts, "boot": boot}
            self.store._keys[sid] = key

    def windows(self) -> dict[str, float]:
        at, value = self._window
        now = self.clock()
        if now - at >= 5.0:
            value = self.store.window_starts()
            self._window = (now, value)
        return value

    # ------------------------------------------------------------------ one batch
    def apply_batch(self, ops: list[dict[str, Any]], max_seq: int) -> ApplyResult:
        conn = self._conn()
        now = self.clock()
        ids = {op["source_id"] for op in ops if op.get("source_id")}
        self.ensure_sources(conn, ids, now)
        self._ensure_partitions(ops)
        windows = self.windows()
        res = ApplyResult()
        touched: dict[str, dict[str, Any]] = {}          # source -> new committed state
        overlay_srt: dict[tuple[int, int], dict[str, Any]] = {}
        stage = _Stage()
        with conn.transaction():
            row = conn.execute("SELECT last_seq FROM ingest_state WHERE name = 'TELEMETRY' FOR UPDATE").fetchone()
            last_seq = int(row[0])
            wm = self._watermark(conn)
            for op in ops:
                if op["seq"] <= last_seq:
                    res.redelivered += 1
                    continue
                kind = op["op"]
                if kind in ("shadow", "stale", "skip"):
                    if kind == "shadow":
                        res.shadow += 1
                    elif kind == "stale":
                        res.stale += 1
                    continue
                key = self.sources[op["source_id"]]["key"] if op.get("source_id") else None
                if kind == "sample":
                    self._sample(op, key, touched, overlay_srt, stage, res, windows, now)
                elif kind == "pid":
                    self._pid(op, key, stage, res, windows)
                elif kind == "srt":
                    self._srt_legacy(op, key, stage, res, windows)
                elif kind == "sync":
                    self._flush(conn, stage, res, wm)
                    self._sync(conn, op, key, res, wm, windows)
            self._flush(conn, stage, res, wm)
            self._update_sources(conn, touched)
            conn.execute("UPDATE ingest_state SET last_seq = GREATEST(last_seq, %s), updated = now() WHERE name = 'TELEMETRY'", (max_seq,))
        res.last_seq = max(last_seq, max_seq)
        # committed: publish the caches
        self.srt_open.update(overlay_srt)
        for sid, st in touched.items():
            self.sources[sid].update(st)
        cutoff = int(now) - 600
        for k in [k for k in self.srt_open if k[1] < cutoff]:
            del self.srt_open[k]
        return res

    def _ensure_partitions(self, ops: list[dict[str, Any]]) -> None:
        by_table: dict[str, list[float]] = {S.RAW_TABLE: [], S.PID_TABLE: [], S.SRT_TABLE: []}
        for op in ops:
            kind = op["op"]
            if kind == "sample":
                by_table[S.RAW_TABLE].append(op["ts"])
                if op.get("srt"):
                    t = op["srt"].get("t")
                    if isinstance(t, (int, float)) and math.isfinite(t):
                        by_table[S.SRT_TABLE].append(float(t))
            elif kind == "pid":
                by_table[S.PID_TABLE].append(op["ts"])
            elif kind == "srt":
                by_table[S.SRT_TABLE].append(op["ts"])
            elif kind == "sync":
                tbl = {"metrics": S.RAW_TABLE, "pid_metrics": S.PID_TABLE, "srt_metrics": S.SRT_TABLE}[op["table"]]
                by_table[tbl] += [r[0] for r in op["rows"]]
        self._avail = {t: self.partitions.available(t, ts) for t, ts in by_table.items() if ts}

    def _has_partition(self, table: str, ts: float) -> bool:
        return S.align(table, ts) in self._avail.get(table, set())

    def _watermark(self, conn: psycopg.Connection) -> float | None:
        row = conn.execute("SELECT value FROM meta WHERE key = 'rollup_watermark'").fetchone()
        return float(row[0]) if row else None

    # ------------------------------------------------------------------ ops
    def _sample(self, op: dict[str, Any], key: int, touched: dict[str, dict[str, Any]], overlay: dict[tuple[int, int], dict[str, Any]],
                stage: "_Stage", res: ApplyResult, windows: dict[str, float], now: float) -> None:
        sid, origin, ts = op["source_id"], op["origin"], op["ts"]
        cur = touched.get(sid) or dict(self.sources[sid])
        if origin == ORIGIN_PROBE:
            if not op["active"]:
                res.inactive += 1
                return
            last_ts = cur["ts"]
            if last_ts is not None and op["boot"] != cur["boot"] and ts < last_ts + HANDOVER_OVERLAP_S:
                res.handover_overlap += 1
                return
        elif ts < windows.get("metrics", 0.0):
            res.stale += 1
            return
        try:
            values = sample_values(op["row"])
        except BadRow as exc:
            res.reject(exc.reason)
            return
        if not self._has_partition(S.RAW_TABLE, ts):
            res.reject("out_of_range")
            return
        link = link_loss.columns(op.get("srt")) if origin == ORIGIN_PROBE else NO_LINK
        stage.samples.append((key, ts, origin) + values + (ses_flags(op["row"]),) + link)
        res.applied_ts.append(ts)
        if cur["ts"] is None or ts >= cur["ts"]:
            cur["origin"], cur["ts"] = origin, ts
        if origin == ORIGIN_PROBE:
            cur["boot"] = op["boot"]
        touched[sid] = cur
        if origin == ORIGIN_PROBE and op.get("srt"):
            self._srt_probe(op["srt"], key, overlay, stage, res)

    def _srt_probe(self, point: dict[str, Any], key: int, overlay: dict[tuple[int, int], dict[str, Any]], stage: "_Stage", res: ApplyResult) -> None:
        try:
            parsed = srt_point(point)
        except BadRow as exc:
            res.reject(exc.reason)
            return
        if parsed is None:
            return
        stamp, vals, t = parsed
        if not self._has_partition(S.SRT_TABLE, stamp):
            res.reject("out_of_range")
            return
        k = (key, stamp)
        state = overlay.get(k) or self.srt_open.get(k)
        if state is None:
            state = self._load_srt(key, stamp)
        if state is not None and state.get("last_t") is not None and t <= state["last_t"]:
            res.srt_guarded += 1                          # a redelivered point
            return
        new = srt_apply(state, vals, t)
        overlay[k] = new
        stage.srt[k] = (new, ORIGIN_PROBE, True)

    def _load_srt(self, key: int, stamp: int) -> dict[str, Any] | None:
        conn = self._conn()
        row = conn.execute(f"SELECT {', '.join(SRT_VALUE_COLS + ('last_t',))} FROM srt_1m WHERE source_key = %s AND ts = %s", (key, stamp)).fetchone()
        return dict(zip(SRT_VALUE_COLS + ("last_t",), row)) if row else None

    def _pid(self, op: dict[str, Any], key: int, stage: "_Stage", res: ApplyResult, windows: dict[str, float]) -> None:
        if op["origin"] == ORIGIN_PROBE and not op["active"]:
            res.inactive += 1
            return
        if op["origin"] == ORIGIN_LEGACY and op["ts"] < windows.get("pid_metrics", 0.0):
            res.stale += 1
            return
        if not self._has_partition(S.PID_TABLE, op["ts"]):
            res.reject("out_of_range", len(op["rates"]))
            return
        for pid, rate in op["rates"]:
            stage.pids.append((key, op["ts"], pid, rate, op["origin"]))

    def _srt_legacy(self, op: dict[str, Any], key: int, stage: "_Stage", res: ApplyResult, windows: dict[str, float]) -> None:
        if op["ts"] < int(windows.get("srt_metrics", 0.0) // 60) * 60:
            res.stale += 1
            return
        if not self._has_partition(S.SRT_TABLE, op["ts"]):
            res.reject("out_of_range")
            return
        staged = stage.srt.get((key, int(op["ts"])))
        if staged is not None and staged[0]["samples"] > op["values"]["samples"]:
            res.srt_guarded += 1                          # an older state of the same minute inside this batch
            return
        stage.srt[(key, int(op["ts"]))] = ({**op["values"], "last_t": None}, ORIGIN_LEGACY, False)

    def _sync(self, conn: psycopg.Connection, op: dict[str, Any], key: int, res: ApplyResult, wm: float | None, windows: dict[str, float]) -> None:
        table = op["table"]
        tbl = {"metrics": S.RAW_TABLE, "pid_metrics": S.PID_TABLE, "srt_metrics": S.SRT_TABLE}[table]
        lo, hi = op["from_ts"], op["to_ts"]
        if op["part"] == 1:
            res.sync_deleted += conn.execute(f"DELETE FROM {tbl} WHERE source_key = %s AND origin = %s AND ts >= %s AND ts < %s",
                                             (key, ORIGIN_LEGACY, lo, hi)).rowcount
        stage = _Stage()
        floor_ = windows.get(table, 0.0)
        if table == "srt_metrics":
            floor_ = int(floor_ // 60) * 60
        for r in op["rows"]:
            ts = r[0]
            if ts < floor_ or not (lo <= ts < hi):
                res.stale += 1
                continue
            if not self._has_partition(tbl, ts):
                res.reject("out_of_range")
                continue
            if table == "metrics":
                try:
                    stage.samples.append((key, ts, ORIGIN_LEGACY) + sample_values(dict(zip(S.ROW_COLUMNS, r[1:]))) + (None,) + NO_LINK)
                except BadRow as exc:
                    res.reject(exc.reason)
            elif table == "pid_metrics":
                stage.pids.append((key, ts, int(r[1]), float(r[2]), ORIGIN_LEGACY))
            else:
                stage.srt[(key, int(ts))] = ({**dict(zip(SRT_VALUE_COLS, r[1:])), "last_t": None}, ORIGIN_LEGACY, False)
        self._flush(conn, stage, res, wm)
        res.sync_rows += len(op["rows"])
        if table == "metrics" and wm is not None and lo < wm:
            # generate_series has no float8 form: iterate over integer minute numbers and multiply back (minutes are exact in float8)
            conn.execute("INSERT INTO rollup_dirty (source_key, minute) SELECT %s, (g.i * 60)::float8 FROM generate_series("
                         "floor(%s::float8 / 60)::bigint, floor((%s::float8 - 0.000001) / 60)::bigint) AS g(i) "
                         "WHERE (g.i * 60)::float8 < %s ON CONFLICT DO NOTHING", (key, lo, hi, wm))

    # ------------------------------------------------------------------ flush
    def _flush(self, conn: psycopg.Connection, stage: "_Stage", res: ApplyResult, wm: float | None) -> None:
        if stage.samples:
            cols = ", ".join(RAW_COLS)
            with conn.cursor() as cur:
                with cur.copy(f"COPY stage_samples ({cols}) FROM STDIN") as copy:
                    for r in stage.samples:
                        copy.write_row(r)
                cur.execute(f"INSERT INTO samples_1s ({cols}) SELECT {cols} FROM stage_samples ON CONFLICT (source_key, ts) DO NOTHING")
                inserted = cur.rowcount
                if wm is not None:
                    cur.execute("INSERT INTO rollup_dirty (source_key, minute) SELECT DISTINCT source_key, floor(ts / 60) * 60 FROM stage_samples "
                                "WHERE ts < %s ON CONFLICT DO NOTHING", (wm,))
                rolled = math.floor((self.clock() - REPORT_LAG_S) / QUARTER_S) * QUARTER_S
                if any(r[1] < rolled for r in stage.samples):
                    # a sample also closes (or opens) a gap of up to 5 s on either side, maybe in the neighbouring quarter hour
                    cur.execute("INSERT INTO report_dirty (source_key, bucket) SELECT DISTINCT source_key, "
                                "(floor((ts + d) / 900) * 900)::bigint FROM stage_samples, (VALUES (-6), (0), (6)) AS v(d) "
                                "WHERE ts < %s ON CONFLICT DO NOTHING", (rolled,))
                cur.execute("TRUNCATE stage_samples")
            res.samples += inserted
            res.samples_conflict += len(stage.samples) - inserted
        if stage.pids:
            cols = "source_key, ts, pid, bitrate, origin"
            with conn.cursor() as cur:
                with cur.copy(f"COPY stage_pid ({cols}) FROM STDIN") as copy:
                    for r in stage.pids:
                        copy.write_row(r)
                cur.execute(f"INSERT INTO pid_1m ({cols}) SELECT {cols} FROM stage_pid ON CONFLICT (source_key, ts, pid) DO NOTHING")
                res.pid_rows += cur.rowcount
                cur.execute("TRUNCATE stage_pid")
        if stage.srt:
            sets = ", ".join(f"{c} = excluded.{c}" for c in SRT_VALUE_COLS + ("origin", "last_t"))
            cols = ", ".join(SRT_ALL)
            # one statement per guard kind: probe points (last_t) and legacy state (samples)
            by_guard: dict[bool, list[tuple]] = {True: [], False: []}
            for (key, stamp), (vals, origin, probe) in stage.srt.items():
                by_guard[probe].append((key, float(stamp)) + tuple(vals[c] for c in SRT_VALUE_COLS) + (origin, vals.get("last_t")))
            with conn.cursor() as cur:
                for probe, batch in by_guard.items():
                    if not batch:
                        continue
                    guard = "srt_1m.last_t IS NULL OR srt_1m.last_t < excluded.last_t" if probe else "srt_1m.samples <= excluded.samples"
                    cur.executemany(f"INSERT INTO srt_1m ({cols}) VALUES ({', '.join(['%s'] * len(SRT_ALL))}) "
                                    f"ON CONFLICT (source_key, ts) DO UPDATE SET {sets} WHERE {guard}", batch)
            res.srt_upserts += len(stage.srt)
        stage.clear()

    def _update_sources(self, conn: psycopg.Connection, touched: dict[str, dict[str, Any]]) -> None:
        if not touched:
            return
        rows = [(self.sources[sid]["key"], st["origin"], st["ts"], st["boot"]) for sid, st in touched.items()]
        keys, origins, stamps, boots = ([r[i] for r in rows] for i in range(4))
        # ONE statement for every touched source (1.1.1; it was one UPDATE per source: about 200 per batch at 2,000 sources x 1 Hz)
        conn.execute("UPDATE sources s SET record_origin = v.o, record_ts = v.t, last_boot = v.b "
                     "FROM unnest(%s::int[], %s::smallint[], %s::float8[], %s::text[]) AS v(k, o, t, b) WHERE s.source_key = v.k", (keys, origins, stamps, boots))


class _Stage:
    def __init__(self) -> None:
        self.samples: list[tuple] = []
        self.pids: list[tuple] = []
        self.srt: dict[tuple[int, int], tuple[dict[str, Any], int, bool]] = {}

    def clear(self) -> None:
        self.samples, self.pids, self.srt = [], [], {}
