"""The writer: ONE ordered JetStream consumer on si.v1.telemetry.> applies decoded messages to PostgreSQL in stream order.

`last_seq` lives in PostgreSQL in the same transaction as the rows (applier.Applier), so the database is the only cursor: ordered consumers
use AckPolicy.NONE, a restart resubscribes from last_seq + 1, and redelivery is harmless (seq <= last_seq is skipped, every insert is
`ON CONFLICT DO NOTHING` or guarded). Design: docs/design/cycle9-metrics-service.md section 2.3.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import psycopg

from .antientropy import AntiEntropy
from .applier import Applier
from .config import ORIGIN_LEGACY, ORIGIN_PROBE, Config
from .log import log
from .metrics import Metrics

STATUS_EVERY_S = 5.0
RESYNC_POLL_S = 5.0
PARTITION_EVERY_S = 3600.0
SCHEMAS = {"sample": "si.telemetry.sample", "pid": "si.telemetry.pid", "srt": "si.telemetry.srt", "sync": "si.telemetry.sync"}
PRODUCERS = {"legacy": r"^legacy-bridge@", "probe": r"^probe-worker@"}
SYNC_TABLES = ("metrics", "pid_metrics", "srt_metrics")
BATCH_BUCKETS = (1.0, 10.0, 50.0, 100.0, 200.0, 500.0, 1000.0, 2000.0)           # messages per database batch
APPLY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)       # seconds per database batch
HOUSEKEEPING_TICK_S = 0.5


@dataclass(frozen=True)
class Delivered:
    subject: str
    seq: int
    data: bytes
    headers: dict[str, str] | None = None


@dataclass(frozen=True)
class StreamInfo:
    first_seq: int
    last_seq: int
    messages: int = 0
    matching: int = 0


class Source(Protocol):
    def stream_info(self) -> StreamInfo: ...
    def start(self, from_seq: int) -> None: ...
    def stop(self) -> None: ...
    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]: ...
    def pending(self) -> int: ...
    def request(self, subject: str, payload: bytes, timeout: float) -> bytes: ...


class BadEvent(ValueError):
    pass


def _ts(value: Any, name: str = "ts") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise BadEvent(f"{name} must be a finite non-negative number")
    return float(value)


def _source_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 512 or "\x00" in value:
        raise BadEvent("source_id must be a non-empty string")
    return value


def decode(d: Delivered) -> dict[str, Any] | None:
    """Delivered message -> op for Applier.apply_batch, None for subjects this service ignores. BadEvent for a malformed event (logged,
    counted and skipped: a poison message must not block the stream)."""
    parts = d.subject.split(".")
    if parts[:3] != ["si", "v1", "telemetry"] or len(parts) < 4 or parts[3] not in SCHEMAS:
        return None
    kind = parts[3]
    if len(parts) != (4 if kind == "sync" else 5):
        return None
    if d.headers and str(d.headers.get("Si-Shadow", "")).lower() == "true":
        return {"op": "shadow", "seq": d.seq}                      # no JSON decode
    try:
        env = json.loads(d.data)
    except ValueError as exc:
        raise BadEvent(f"bad JSON: {exc}") from exc
    if not isinstance(env, dict) or env.get("v") != 1 or not isinstance(env.get("data"), dict):
        raise BadEvent("unsupported envelope")
    if env.get("schema") != SCHEMAS[kind]:
        raise BadEvent(f"schema must be {SCHEMAS[kind]}")
    data = env["data"]
    origin_name = data.get("origin")
    if origin_name not in PRODUCERS:
        raise BadEvent("origin must be legacy or probe")
    producer = env.get("producer")
    if not isinstance(producer, str) or not re.search(PRODUCERS[origin_name], producer):
        raise BadEvent(f"producer {producer!r} does not match origin {origin_name}")
    if data.get("shadow") is True:
        return {"op": "shadow", "seq": d.seq}
    origin = ORIGIN_LEGACY if origin_name == "legacy" else ORIGIN_PROBE
    if kind == "sync":
        return _sync(d, data, origin)
    sid = _source_id(env.get("source_id"))
    if kind == "sample":
        row = data.get("row")
        if not isinstance(row, dict):
            raise BadEvent("row must be an object")
        ts = _ts(row.get("ts", env.get("ts")), "row.ts")
        op = {"op": "sample", "seq": d.seq, "source_id": sid, "origin": origin, "ts": ts, "row": row, "srt": None,
              "active": data.get("active") is True, "boot": str(data.get("boot", ""))}
        if origin == ORIGIN_PROBE:
            if not isinstance(data.get("active"), bool):
                raise BadEvent("active must be a boolean")
            srt = data.get("srt")
            if srt is not None and not isinstance(srt, dict):
                raise BadEvent("srt must be an object or null")
            op["srt"] = srt
        return op
    if kind == "pid":
        rates = data.get("rates")
        if not isinstance(rates, dict):
            raise BadEvent("rates must be an object")
        out: list[tuple[int, float]] = []
        for k, v in rates.items():
            try:
                pid = int(k)
            except ValueError as exc:
                raise BadEvent("rates keys must be PIDs") from exc
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not -(2 ** 31) <= pid < 2 ** 31:
                continue                                            # a NaN/null rate cannot be stored (NOT NULL in legacy)
            out.append((pid, float(v)))
        return {"op": "pid", "seq": d.seq, "source_id": sid, "origin": origin, "ts": _ts(data.get("ts", env.get("ts")), "data.ts"),
                "rates": out, "active": data.get("active") is True}
    # srt (legacy only)
    if origin != ORIGIN_LEGACY:
        raise BadEvent("si.telemetry.srt is a legacy-bridge message")
    values: dict[str, Any] = {}
    for col in ("samples", "rtt_n", "packets_unique", "packets_lost", "packets_dropped", "packets_retransmitted", "packets_belated"):
        v = data.get(col)
        if type(v) is not int:
            raise BadEvent(f"{col} must be an integer")
        values[col] = v
    for col in ("rtt_sum", "buffer_sum", "latency_sum", "rate_sum"):
        values[col] = _ts(data.get(col), col) if data.get(col) is not None else _bad(col)
    for col in ("rtt_min", "rtt_max"):
        v = data.get(col)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))):
            raise BadEvent(f"{col} must be a number or null")
        values[col] = None if v is None else float(v)
    return {"op": "srt", "seq": d.seq, "source_id": sid, "origin": origin, "ts": _ts(data.get("ts"), "data.ts"), "values": values}


def _bad(col: str) -> Any:
    raise BadEvent(f"{col} is required")


def _sync(d: Delivered, data: dict[str, Any], origin: int) -> dict[str, Any]:
    if origin != ORIGIN_LEGACY:
        raise BadEvent("si.telemetry.sync is a legacy-bridge message")
    table = data.get("table")
    if table not in SYNC_TABLES:
        raise BadEvent("unknown table")
    for name in ("part", "parts"):
        if type(data.get(name)) is not int or data[name] < 1:
            raise BadEvent(f"{name} must be a positive integer")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise BadEvent("rows must be a list")
    width = {"metrics": 24, "pid_metrics": 3, "srt_metrics": 14}[table]       # ts + the columns after stream_id
    clean: list[list[Any]] = []
    for r in rows:
        if not isinstance(r, list) or len(r) != width:
            raise BadEvent(f"{table} sync rows must have {width} elements")
        _ts(r[0], "row ts")
        clean.append(r)
    return {"op": "sync", "seq": d.seq, "source_id": _source_id(data.get("stream_id")), "origin": origin, "table": table,
            "from_ts": _ts(data.get("from_ts"), "from_ts"), "to_ts": _ts(data.get("to_ts"), "to_ts"), "part": data["part"],
            "parts": data["parts"], "rows": clean, "request_id": data.get("request_id"),
            "window_start_ts": data.get("window_start_ts")}


class Ingest:
    def __init__(self, cfg: Config, store: Any, applier: Applier, source: Source, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.applier, self.source = cfg, store, applier, source
        self.metrics = metrics or Metrics("metrics_writer_")
        self.clock = clock
        self.last_seq = 0
        self.last_progress = clock()
        self.subscribed = False
        self.force_resync = threading.Event()
        self.antientropy = AntiEntropy(cfg, store, source, self.metrics, clock)
        self.backoff = 0.0
        self.last_status = self.last_resync_poll = self.last_partitions = 0.0
        self.lag_messages = 0
        self.lag_s = 0.0
        self.last_applied_ts = 0.0
        self.gap_stream_messages = 0
        self.info = StreamInfo(1, 0)
        self.gap_check = False
        self.first_batch = False
        self.failures: dict[tuple[int, str], int] = {}

    # ------------------------------------------------------------------ (re)subscription
    def subscribe(self) -> None:
        self.last_seq = self.store.last_seq()
        info = self.source.stream_info()
        self.info = info
        if self.last_seq > info.last_seq:
            log("ingest.stream_reset", level="warning", last_seq=self.last_seq, stream_last_seq=info.last_seq)
            self.last_seq = max(info.first_seq - 1, 0)
            self.store.set_last_seq(self.last_seq)
            self.force_resync.set()
        elif self.last_seq == 0 and self.cfg.ingest_start == "new":
            self.last_seq = info.last_seq
            self.store.set_last_seq(self.last_seq)
            log("ingest.start_new", from_seq=self.last_seq + 1)
        self.gap_check = info.first_seq > self.last_seq + 1 and self.last_seq > 0
        self.source.start(self.last_seq + 1)
        self.first_batch = True
        self.subscribed = True
        log("ingest.subscribed", from_seq=self.last_seq + 1, stream_first_seq=info.first_seq, stream_last_seq=info.last_seq)

    def unsubscribe(self) -> None:
        self.subscribed = False
        try:
            self.source.stop()
        except Exception:
            pass

    # ------------------------------------------------------------------ one batch
    def step(self, wait_s: float | None = None) -> int:
        if not self.subscribed:
            self.subscribe()
        batch = self.source.get_batch(self.cfg.batch_max, self.cfg.batch_ms / 1000 if wait_s is None else wait_s)
        if not batch:
            self.last_progress = self.clock()
            return 0
        if self.first_batch:
            self.first_batch = False
            if self.gap_check and batch[0].seq > self.last_seq + 1:
                lost = batch[0].seq - (self.last_seq + 1)
                log("ingest.gap", level="warning", expected=self.last_seq + 1, got=batch[0].seq)
                log("ingest.native_gap", level="warning", from_seq=self.last_seq + 1, to_seq=batch[0].seq - 1, stream_messages=lost)
                self.metrics.inc("ingest_gaps_total")
                self.metrics.inc("native_gap_messages_total", lost)          # probe rows in the gap are lost; legacy rows are repaired
                self.gap_stream_messages += lost
                self.force_resync.set()
        ops: list[dict[str, Any]] = []
        for d in batch:
            try:
                op = decode(d)
            except BadEvent as exc:
                self.metrics.inc("events_rejected_total")
                log("ingest.bad_event", level="warning", seq=d.seq, subject=d.subject, error=str(exc)[:200])
                continue
            if op is not None:
                ops.append(op)
        started = time.monotonic()
        result = self._apply_guarded(ops, batch[0].seq, batch[-1].seq)
        took = time.monotonic() - started
        applied_at = self.clock()
        self.last_seq = result.last_seq
        self.last_progress = applied_at
        self._count(result, applied_at)
        self._observe_batch(len(batch), took)
        return len(batch)

    def _observe_batch(self, messages: int, apply_s: float) -> None:
        """1.1.1 writer telemetry: how big the batches are, how long a database batch takes, how much sits in the local queue."""
        m = self.metrics
        m.observe_many("batch_messages", [float(messages)], BATCH_BUCKETS)
        m.observe_many("apply_seconds", [apply_s], APPLY_BUCKETS)
        depth = getattr(self.source, "queue_size", None)
        if depth is not None:
            m.set("queue_depth", depth())

    # ------------------------------------------------------------------ poison messages (D1)
    @staticmethod
    def _transient(exc: BaseException) -> bool:
        """Errors that say nothing about the message: connectivity, pool timeouts, deadlocks and serialization failures, shutdowns."""
        return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError, TimeoutError, ConnectionError, OSError)) or \
            type(exc).__module__.startswith("psycopg_pool")

    def _apply_guarded(self, ops: list[dict[str, Any]], first_seq: int, max_seq: int) -> Any:
        """_apply, but a batch that fails deterministically (the same non-transient error on the same first sequence) `poison_max_attempts` times
        in a row is bisected by applying the ops one by one; an op that still fails is parked in `dead_letter` and the cursor moves past it.
        Transient errors (database down) never count: they always retry, so nothing is parked because of an outage."""
        try:
            result = self._apply(ops, max_seq)
        except Exception as exc:
            if self._transient(exc):
                raise
            key = (first_seq, type(exc).__name__)
            self.failures = {key: self.failures.get(key, 0) + 1}               # only the current head of line is counted
            attempts = self.failures[key]
            if attempts < self.cfg.poison_max_attempts:
                raise
            log("ingest.poison_isolating", level="error", first_seq=first_seq, max_seq=max_seq, attempts=attempts, error=str(exc).strip()[:300])
            result = self._isolate(ops, max_seq, attempts, exc)
        self.failures = {}
        return result

    def _isolate(self, ops: list[dict[str, Any]], max_seq: int, attempts: int, first_error: BaseException) -> Any:
        self.applier.reset()
        result = None
        parked = 0
        for op in ops:
            try:
                result = self.applier.apply_batch([op], op["seq"])
            except Exception as exc:
                if self._transient(exc):
                    raise                                                         # nothing is lost: the whole step is retried
                self.applier.reset()
                self.store.park(op, f"{type(exc).__name__}: {str(exc).strip()}", attempts)
                self.metrics.inc("dead_letter_total")
                parked += 1
                log("ingest.dead_letter", level="error", seq=op["seq"], op=op.get("op"), source_id=op.get("source_id"), attempts=attempts,
                    error=f"{type(exc).__name__}: {str(exc).strip()[:300]}")
                result = self.applier.apply_batch([], op["seq"])
        if parked:
            self.publish_status()                                                 # surface the dead letter in /v1/metrics/stats at once
        else:
            log("ingest.poison_not_reproduced", level="warning", error=str(first_error).strip()[:200])     # the ops applied one by one
        return self.applier.apply_batch([], max_seq) if result is None or result.last_seq < max_seq else result

    def _apply(self, ops: list[dict[str, Any]], max_seq: int) -> Any:
        try:
            return self.applier.apply_batch(ops, max_seq)
        except (psycopg.errors.DataError, psycopg.errors.IntegrityError, UnicodeError) as exc:
            log("ingest.batch_data_error", level="error", error=str(exc).strip()[:300], ops=len(ops))
        self.applier.reset()
        result = None
        for op in ops:
            try:
                result = self.applier.apply_batch([op], op["seq"])
            except (psycopg.errors.DataError, psycopg.errors.IntegrityError, UnicodeError) as exc:
                self.metrics.inc("events_rejected_total")
                log("ingest.bad_event", level="error", seq=op["seq"], error=f"database refused it: {str(exc).strip()[:200]}")
                self.applier.reset()
                result = self.applier.apply_batch([], op["seq"])
        return self.applier.apply_batch([], max_seq) if result is None or result.last_seq < max_seq else result

    def _count(self, res: Any, applied_at: float) -> None:
        m = self.metrics
        m.inc('rows_total{table="samples_1s"}', res.samples)
        m.inc('rows_total{table="pid_1m"}', res.pid_rows)
        m.inc('rows_total{table="srt_1m"}', res.srt_upserts)
        m.inc("rows_noop_total", res.samples_conflict)
        m.inc("shadow_skipped_total", res.shadow)
        m.inc("inactive_skipped_total", res.inactive)
        m.inc("stale_total", res.stale)
        m.inc("handover_overlap_dropped_total", res.handover_overlap)
        m.inc("srt_redelivered_total", res.srt_guarded)
        m.inc("sync_rows_total", res.sync_rows)
        m.inc("sync_deleted_total", res.sync_deleted)
        for reason, n in res.rejected.items():
            m.inc(f'rows_rejected_total{{reason="{reason}"}}', n)
        lags = [max(0.0, applied_at - ts) for ts in res.applied_ts]
        if lags:
            m.observe_many("lag_seconds", lags)
            self.lag_s = max(lags)
            self.last_applied_ts = max(res.applied_ts)
        m.set("last_seq", res.last_seq)

    # ------------------------------------------------------------------ housekeeping
    def housekeeping(self) -> None:
        now = self.clock()
        if now - self.last_status >= STATUS_EVERY_S:
            self.last_status = now
            self.publish_status()
        if now - self.last_resync_poll >= RESYNC_POLL_S:
            self.last_resync_poll = now
            if self.store.get_meta("resync_requested"):
                self.store.set_meta("resync_requested", False)
                self.force_resync.set()
        if now - self.last_partitions >= PARTITION_EVERY_S:
            self.last_partitions = now
            self.applier.partitions.ensure_ahead(back_hours=2)        # a failed CronJob cannot stop ingest
        lag = self.lag_s if self.lag_messages else 0.0
        if lag < self.cfg.max_lag_for_antientropy_s:
            self.antientropy.tick(force=self.force_resync.is_set())
            self.force_resync.clear()

    def publish_status(self) -> None:
        info = self.source.stream_info()
        self.lag_messages = max(0, self.source.pending())
        lag_s = max(0.0, self.clock() - self.last_applied_ts) if self.last_applied_ts and self.lag_messages else 0.0
        self.metrics.set("lag_messages", self.lag_messages)
        self.metrics.set("backlog_seconds", lag_s)
        self.store.set_meta("ingest_status", {"stream_last_seq": info.last_seq, "lag_messages": self.lag_messages, "lag_s": round(lag_s, 3),
                                              "updated": self.clock(), "gap_stream_messages": self.gap_stream_messages,
                                              "last_applied_ts": self.last_applied_ts or None, "dead_letter": self._dead_letter()})

    def _dead_letter(self) -> dict[str, Any]:
        try:
            summary = self.store.dead_letter_summary()
        except Exception:                                                        # table not migrated yet: the log line of the parked op is the record
            summary = {"count": int(self.metrics.counters.get("dead_letter_total", 0)), "last_seq": None}
        self.metrics.set("dead_letter_rows", summary["count"])
        return summary

    def _stalled_lag(self) -> None:
        self.metrics.set("backlog_seconds", max(self.metrics.gauges.get("backlog_seconds", 0.0), self.clock() - self.last_progress))

    # ------------------------------------------------------------------ loop
    def _timed_housekeeping(self) -> None:
        started = time.monotonic()
        try:
            self.housekeeping()
        finally:
            self.metrics.observe_many("housekeeping_seconds", [time.monotonic() - started], APPLY_BUCKETS)

    def _housekeeping_loop(self, stop: threading.Event) -> None:
        """1.1.1: status, resync poll, partitions and anti-entropy in their own thread. They used to run on the ingest thread between two batches, where one slow
        digest (a scan of the last 2 hours of samples_1s), a 5 s NATS request without responder or a slow `consumer_info` held the whole stream back; with a
        lag of 2,000 messages per second every stalled second is a second of lag. A failure here never stops ingest (it is logged and counted)."""
        while not stop.wait(HOUSEKEEPING_TICK_S):
            try:
                self._timed_housekeeping()
            except Exception as exc:
                self.metrics.inc("housekeeping_errors_total")
                log("ingest.housekeeping_error", level="warning", error=f"{type(exc).__name__}: {str(exc).strip()[:300]}")
                if stop.wait(5.0):                                      # an outage is the ingest loop's business (it backs off and resubscribes); do not log 2 lines a second
                    return

    def run_forever(self, stop: threading.Event) -> None:
        threaded = bool(getattr(self.cfg, "housekeeping_thread", False))
        thread = None
        if threaded:
            thread = threading.Thread(target=self._housekeeping_loop, args=(stop,), name="housekeeping", daemon=True)
            thread.start()
        while not stop.is_set():
            try:
                self.step()
                if not threaded:
                    self._timed_housekeeping()
                self.backoff = 0.0
            except psycopg.Error as exc:
                self._stalled_lag()
                self.backoff = min(30.0, max(1.0, self.backoff * 2))
                log("ingest.db_error", level="error", error=str(exc).strip()[:300], backoff_s=self.backoff)
                self.applier.reset()
                self.unsubscribe()
                stop.wait(self.backoff)
            except Exception as exc:
                self._stalled_lag()
                self.backoff = min(30.0, max(1.0, self.backoff * 2))
                log("ingest.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:300]}", backoff_s=self.backoff)
                self.unsubscribe()
                stop.wait(self.backoff)
        self.unsubscribe()
        if thread is not None:
            thread.join(timeout=10)
