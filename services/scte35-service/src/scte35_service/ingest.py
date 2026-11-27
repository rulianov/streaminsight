"""Ingest: ONE ordered JetStream consumer on si.v1.scte35.> applies `event` and `sync` messages to PostgreSQL in stream order.

`last_seq` lives in PostgreSQL, in the same transaction as the rows (store.apply_batch), so the database is the only cursor:
ordered consumers use AckPolicy.NONE, a restart resubscribes from last_seq + 1, and redelivery is harmless (seq <= last_seq is
skipped; the (id, ts) upsert and the event_uuid insert are no-ops). Design: docs/design/cycle8-scte35-service.md section 5.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import psycopg

from .antientropy import AntiEntropy
from .config import Config
from .derive import BadValue, clean_text, derive, int_affinity, loads_event, text_affinity
from .log import log
from .metrics import Metrics
from .store import PgStore

PRUNE_EVERY_S = 3600.0
STATUS_EVERY_S = 5.0
RESYNC_POLL_S = 5.0
WINDOW_CACHE_S = 5.0
EVENT_SCHEMA, SYNC_SCHEMA = "si.scte35.event", "si.scte35.sync"
PRODUCERS = {"legacy": r"^legacy-bridge@", "analysis": r"^ts-analysis@", "probe": r"^probe-worker@"}


@dataclass(frozen=True)
class Delivered:
    subject: str
    seq: int
    data: bytes


@dataclass(frozen=True)
class StreamInfo:
    first_seq: int
    last_seq: int
    messages: int = 0           # retained messages of the whole stream (0 = unknown)
    matching: int = 0           # retained messages on this service's subject filter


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
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BadEvent(f"{name} must be a finite number")
    return float(value)


def legacy_event_uuid(row_id: int, ts: float) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-core/scte35/{row_id}/{ts!r}"))


def _columns(command: Any, event_id: Any, pts_time: Any, counter: list[int]) -> dict[str, Any]:
    try:
        cmd = text_affinity(command, "command")
    except BadValue as exc:
        raise BadEvent(str(exc)) from exc
    out = {"command": cmd}
    for name, value in (("event_id", event_id), ("pts_time", pts_time)):
        out[name], mismatch = int_affinity(value)
        counter[0] += mismatch
    return out


def _legacy_row(raw: list | tuple, counter: list[int]) -> tuple[dict[str, Any], Any]:
    """[id, ts, stream_id, command, event_id, pts_time, data text] -> (row dict, derived)."""
    if len(raw) < 7 or type(raw[0]) is not int or raw[0] < 1 or not isinstance(raw[6], str):
        raise BadEvent("malformed legacy row")
    try:
        stream_id = clean_text(raw[2], "stream_id")
        data = clean_text(raw[6], "data")
    except BadValue as exc:
        raise BadEvent(str(exc)) from exc
    ts = _ts(raw[1])
    row = {"id": raw[0], "ts": ts, "stream_id": stream_id, **_columns(raw[3], raw[4], raw[5], counter), "data": data,
           "origin": "legacy", "kind": "file" if stream_id.startswith("file:") else "live", "analysis_id": None, "path": None,
           "event_uuid": legacy_event_uuid(raw[0], ts)}
    return row, derive(loads_event(data))


def decode(d: Delivered, now: float, retention_s: float, window_start_ts: float = 0.0, id_base: int = 1_000_000_000
           ) -> dict[str, Any] | None:
    """Delivered message -> op for PgStore.apply_batch, or None for subjects this service ignores.
    Raises BadEvent for a malformed event (the caller logs, counts and skips it: a poison message must not block the stream).
    The returned op carries `mismatches` (affinity mismatches, for the metric)."""
    kind = d.subject.rsplit(".", 1)[-1]
    if kind not in ("event", "sync") or d.subject.count(".") != 3:
        return None
    try:
        env = json.loads(d.data)
    except ValueError as exc:
        raise BadEvent(f"bad JSON: {exc}") from exc
    if not isinstance(env, dict) or env.get("v") != 1 or not isinstance(env.get("data"), dict):
        raise BadEvent("unsupported envelope")
    data = env["data"]
    producer = env.get("producer")
    counter = [0]
    floor = now - retention_s
    if kind == "sync":
        return _decode_sync(d, env, data, producer, counter)
    if env.get("schema") != EVENT_SCHEMA:
        raise BadEvent("schema must be si.scte35.event")
    legacy_id, analysis_id = data.get("legacy_id"), data.get("analysis_id")
    if legacy_id is not None and analysis_id is not None:
        raise BadEvent("legacy_id and analysis_id are mutually exclusive")
    origin = "legacy" if legacy_id is not None else "analysis" if analysis_id is not None else "probe"
    if not isinstance(producer, str) or not re.search(PRODUCERS[origin], producer):
        raise BadEvent(f"producer {producer!r} does not match origin {origin}")
    ts = _ts(env.get("ts"))
    if origin == "legacy":
        if type(legacy_id) is not int or not 1 <= legacy_id < id_base:
            raise BadEvent("legacy_id must be a positive integer below the native id base")
        if data.get("shadow") is True:
            return {"op": "shadow", "seq": d.seq}
        if ts < max(window_start_ts, floor):
            return {"op": "stale", "seq": d.seq}
        columns = data.get("columns")
        event = data.get("event")
        stream_id = env.get("source_id")
        if event is None:
            text = data.get("data_text")
            if not isinstance(text, str):
                raise BadEvent("event is null and data_text is missing")
        else:
            if not isinstance(event, dict):
                raise BadEvent("event must be an object")
            text = json.dumps(event)
        if not isinstance(columns, dict):
            summary = (event or {}).get("summary") if isinstance(event, dict) else None
            summary = summary if isinstance(summary, dict) else {}
            columns = {"command": (event or {}).get("command", "unknown") if isinstance(event, dict) else "unknown",
                       "event_id": summary.get("event_id"), "pts_time": summary.get("pts_time")}
        row, derived = _legacy_row([legacy_id, ts, stream_id, columns.get("command"), columns.get("event_id"),
                                    columns.get("pts_time"), text], counter)
        row["event_uuid"] = _uuid(env.get("id"))
        return {"op": "legacy", "seq": d.seq, "row": row, "derived": derived, "mismatches": counter[0]}
    # ts-analysis (analysis) and probe events: native rows
    event = data.get("event")
    if not isinstance(event, dict):
        raise BadEvent("event must be an object")
    if data.get("shadow") is True:
        return {"op": "shadow", "seq": d.seq}
    if origin == "analysis" and (type(analysis_id) is not int or analysis_id < 1):
        raise BadEvent("analysis_id must be a positive integer")
    stream_id = env.get("source_id")
    try:
        stream_id = clean_text(stream_id, "source_id")
        path = data.get("path")
        path = clean_text(path, "path") if path is not None else None
    except BadValue as exc:
        raise BadEvent(str(exc)) from exc
    event_ts = _ts(event.get("timestamp", ts), "event.timestamp")           # Store.scte35: event.get("timestamp", time.time())
    if event_ts < floor:
        return {"op": "stale", "seq": d.seq}
    summary = event.get("summary", {})
    summary = summary if isinstance(summary, dict) else {}
    row = {"ts": event_ts, "stream_id": stream_id, **_columns(event.get("command", "unknown"), summary.get("event_id"),
                                                               summary.get("pts_time"), counter),
           "data": json.dumps(event), "origin": origin, "kind": "file" if stream_id.startswith("file:") else "live",
           "analysis_id": analysis_id if origin == "analysis" else None, "path": path, "event_uuid": _uuid(env.get("id"))}
    return {"op": "native", "seq": d.seq, "row": row, "derived": derive(event), "mismatches": counter[0], "ts": event_ts}


def _uuid(value: Any) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError as exc:
        raise BadEvent("id must be a UUID") from exc


def _decode_sync(d: Delivered, env: dict, data: dict, producer: Any, counter: list[int]) -> dict[str, Any]:
    if env.get("schema") != SYNC_SCHEMA or data.get("origin") != "legacy":
        raise BadEvent("schema must be si.scte35.sync with origin legacy")
    if not isinstance(producer, str) or not re.search(PRODUCERS["legacy"], producer):
        raise BadEvent("sync producer must be legacy-bridge")
    for name in ("from_id", "to_id", "upto_id"):
        if type(data.get(name)) is not int:
            raise BadEvent(f"{name} must be an integer")
    rows, derived = [], []
    for raw in data.get("rows") or []:
        if not isinstance(raw, list):
            raise BadEvent("sync rows must be 7-element arrays")
        row, dv = _legacy_row(raw, counter)
        rows.append(row)
        derived.append(dv)
    return {"op": "sync", "seq": d.seq, "rows": rows, "derived": derived, "from_id": data["from_id"], "to_id": data["to_id"],
            "upto_id": data["upto_id"], "floor_ts": _ts(data.get("floor_ts"), "floor_ts"),
            "window_start_ts": data.get("window_start_ts"), "request_id": data.get("request_id"), "mismatches": counter[0]}


class Ingest:
    def __init__(self, cfg: Config, store: PgStore, source: Source, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.source = cfg, store, source
        self.metrics = metrics or Metrics("scte35_")
        self.clock = clock
        self.last_seq = 0
        self.last_progress = clock()
        self.subscribed = False
        self.last_applied_ts = 0.0
        self.force_resync = threading.Event()
        self.antientropy = AntiEntropy(cfg, store, source, self.metrics, clock)
        self.backoff = 0.0
        self.db_ok = True
        self.last_prune = 0.0
        self.last_status = 0.0
        self.last_resync_poll = 0.0
        self.last_ae = 0.0
        self.lag_messages = 0
        self.synced_changed = 0       # sync messages that changed rows since the last request (the repaired mismatches)
        self.native_gap_messages = 0
        self.gap_stream_messages = 0
        self.info = StreamInfo(1, 0)
        self._window = (0.0, 0.0)     # (read at, value)
        self.gap_check = False
        self.first_batch = False

    # ------------------------------------------------------------------ (re)subscription
    def subscribe(self) -> None:
        self.last_seq = self.store.last_seq()
        info = self.source.stream_info()
        self.info = info
        if self.last_seq > info.last_seq:
            # the stream was recreated: our cursor is ahead of it
            log("ingest.stream_reset", level="warning", last_seq=self.last_seq, stream_last_seq=info.last_seq)
            self.last_seq = max(info.first_seq - 1, 0)
            self.store.set_last_seq(self.last_seq)
            self.force_resync.set()
        elif self.last_seq == 0 and self.cfg.ingest_start == "new":
            # first start with SC_INGEST_START=new: skip the retained native events (the legacy rows come from the bridge window)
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

    def window_start_ts(self) -> float:
        now = self.clock()
        if now - self._window[0] >= WINDOW_CACHE_S:
            self._window = (now, float(self.store.get_meta("window_start_ts") or 0.0))
        return self._window[1]

    # ------------------------------------------------------------------ one batch
    def step(self, wait_s: float | None = None) -> int:
        """Fetch up to batch_max messages (or batch_ms), apply them in one transaction. Returns the number applied."""
        if not self.subscribed:
            self.subscribe()
        batch = self.source.get_batch(self.cfg.batch_max, self.cfg.batch_ms / 1000 if wait_s is None else wait_s)
        if not batch:
            self.last_progress = self.clock()
            return 0
        if self.first_batch:
            self.first_batch = False
            if batch[0].seq > self.last_seq + 1 and self.gap_check:
                # messages were evicted by the stream limits while the service was down: legacy rows are repaired by anti-entropy,
                # native rows inside the gap are lost (design section 5)
                lost = batch[0].seq - (self.last_seq + 1)
                native = self.estimate_native_gap(lost)
                log("ingest.gap", level="warning", expected=self.last_seq + 1, got=batch[0].seq)
                log("ingest.native_gap", level="warning", from_seq=self.last_seq + 1, to_seq=batch[0].seq - 1, stream_messages=lost,
                    native_messages_estimate=native)
                self.metrics.inc("ingest_gaps_total")
                self.metrics.inc("ingest_gap_stream_messages_total", lost)
                self.metrics.inc("native_gap_messages_total", native)
                self.gap_stream_messages += lost
                self.native_gap_messages += native
                self.force_resync.set()
        now = self.clock()
        window = self.window_start_ts()
        retention_s = self.cfg.retention_days * 86400
        ops: list[dict[str, Any]] = []
        for d in batch:
            try:
                op = decode(d, now, retention_s, window, self.cfg.id_base)
            except BadEvent as exc:
                self.metrics.inc("events_rejected_total")
                log("ingest.bad_event", level="warning", seq=d.seq, subject=d.subject, error=str(exc)[:200])
                continue
            if op is not None:
                ops.append(op)
        result = self._apply(ops, batch[-1].seq)
        self.last_seq = result.last_seq
        self.last_progress = self.clock()
        self._count(ops, result, now)
        return len(batch)

    def estimate_native_gap(self, lost: int) -> int:
        """Evicted messages are gone, so their subject and origin cannot be read; `lost` (a sequence range) also covers the other
        subjects of the stream (alarms, analysis.done) and the legacy-bridge events. Estimate the native (ts-analysis / probe) share:
        the filter's share of the retained stream, times the native share of the stored rows. Cycle 8 finding F4 (it used to be `lost`)."""
        info = self.info
        in_filter = min(1.0, info.matching / info.messages) if info.messages else 1.0
        stats = self.store.stats()
        native = stats["native_rows"] / stats["rows"] if stats["rows"] else 1.0
        return round(lost * in_filter * native)

    def _apply(self, ops: list[dict[str, Any]], max_seq: int) -> Any:
        try:
            return self.store.apply_batch(ops, max_seq)
        except (psycopg.errors.DataError, psycopg.errors.IntegrityError, UnicodeError) as exc:
            # A value PostgreSQL refuses must not stall the stream forever: apply the ops one by one and skip the failing one.
            log("ingest.batch_data_error", level="error", error=str(exc).strip()[:300], ops=len(ops))
        result = None
        for op in ops:
            try:
                result = self.store.apply_batch([op], op["seq"])
            except (psycopg.errors.DataError, psycopg.errors.IntegrityError, UnicodeError) as exc:
                self.metrics.inc("events_rejected_total")
                log("ingest.bad_event", level="error", seq=op["seq"], error=f"database refused it: {str(exc).strip()[:200]}")
                result = self.store.apply_batch([], op["seq"])
        return self.store.apply_batch([], max_seq) if result is None or result.last_seq < max_seq else result

    def _count(self, ops: list[dict[str, Any]], result: Any, now: float) -> None:
        m = self.metrics
        m.inc('rows_total{origin="legacy"}', result.inserted + result.replaced)
        m.inc('rows_total{origin="native"}', result.native_inserted)
        m.inc("rows_noop_total", result.noop)
        m.inc("ingest_conflicting_duplicates_total", len(result.conflicting))
        for c in result.conflicting:
            log("ingest.conflicting_duplicate", level="warning", msg="event dropped: its id is already stored with a different payload",
                **c)
        m.inc("sync_upserted_total", result.sync_upserted)
        m.inc("sync_deleted_total", result.sync_deleted)
        m.inc("shadow_skipped_total", sum(1 for o in ops if o["op"] == "shadow"))
        m.inc("stale_events_total", sum(1 for o in ops if o["op"] == "stale"))
        m.inc("affinity_mismatch_total", sum(o.get("mismatches", 0) for o in ops))
        syncs = [o for o in ops if o["op"] == "sync"]
        if syncs:
            m.inc("sync_messages_total", len(syncs))
            if result.sync_upserted or result.sync_deleted:
                self.synced_changed += len(syncs)
                log("ingest.sync_applied", upserted=result.sync_upserted, deleted=result.sync_deleted, messages=len(syncs))
        for op in ops:
            if op["op"] == "legacy" and op["row"]["kind"] == "live":
                # file rows are inserted when the analysis ends (ts minutes in the past): only live rows measure latency
                m.observe("ingest_received_minus_ts_seconds", max(0.0, now - op["row"]["ts"]))
                self.last_applied_ts = op["row"]["ts"]
        mismatches = sum(o.get("mismatches", 0) for o in ops)
        if mismatches:
            log("ingest.affinity_mismatch", level="warning", count=mismatches)
        m.set("ingest_last_seq", result.last_seq)

    # ------------------------------------------------------------------ housekeeping between batches
    def housekeeping(self) -> None:
        now = self.clock()
        if now - self.last_status >= STATUS_EVERY_S:
            self.last_status = now
            self.publish_status()
        if now - self.last_resync_poll >= RESYNC_POLL_S:
            self.last_resync_poll = now
            if self.store.get_meta("resync_requested"):
                self.store.set_meta("resync_requested", "")
                self.force_resync.set()
        if now - self.last_prune >= PRUNE_EVERY_S:
            self.last_prune = now
            self.refresh_counts(now)                          # cycle 22: snapshot the report counts BEFORE the prune drops their rows
            pruned = self.store.prune(self.cfg.retention_days)
            if pruned:
                log("scte35.pruned", count=pruned)
        due = self.cfg.anti_entropy_s > 0 and now - self.last_ae >= self.cfg.anti_entropy_s
        if (due or self.force_resync.is_set()) and self.lag_messages < self.cfg.max_lag_for_antientropy:
            self.force_resync.clear()
            self.last_ae = now
            self.metrics.set("antientropy_mismatched_blocks", self.synced_changed)
            self.synced_changed = 0
            self.antientropy.run()

    def refresh_counts(self, now: float) -> None:
        try:
            out = self.store.refresh_counts(now, self.cfg.retention_days, getattr(self.cfg, "counts_retention_days", 400))
            log("scte35.counts_refreshed", **{k: v for k, v in out.items() if k != "ranges"})
        except psycopg.Error as exc:                            # never stop the ingest for the report counts
            log("scte35.counts_failed", level="warning", error=str(exc).strip()[:200])

    def publish_status(self) -> None:
        info = self.source.stream_info()
        self.lag_messages = max(0, self.source.pending())
        lag_s = max(0.0, self.clock() - self.last_applied_ts) if self.last_applied_ts and self.lag_messages else 0.0
        self.metrics.set("ingest_lag_messages", self.lag_messages)
        self.metrics.set("ingest_lag_seconds", lag_s)
        self.store.set_meta("ingest_status", json.dumps({
            "stream_last_seq": info.last_seq, "ingest_lag_messages": self.lag_messages, "ingest_lag_s": round(lag_s, 3),
            "updated": self.clock(), "mismatched_blocks": self.metrics.gauges.get("antientropy_mismatched_blocks", 0),
            "native_gap_messages": self.native_gap_messages, "gap_stream_messages": self.gap_stream_messages}))

    def _stalled_lag(self) -> None:
        """The lag gauge must not freeze at its last value while a batch cannot be fetched or applied (cycle 8 finding F3): it is at
        least the time since the last successful step."""
        self.metrics.set("ingest_lag_seconds", max(self.metrics.gauges.get("ingest_lag_seconds", 0.0), self.clock() - self.last_progress))

    # ------------------------------------------------------------------ loop
    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.step()
                self.housekeeping()
                self.db_ok, self.backoff = True, 0.0
            except psycopg.Error as exc:
                self.db_ok = False
                self._stalled_lag()
                self.backoff = min(30.0, max(1.0, self.backoff * 2))
                log("ingest.db_error", level="error", error=str(exc).strip()[:300], backoff_s=self.backoff)
                self.unsubscribe()                 # resubscribe from the stored last_seq + 1
                stop.wait(self.backoff)
            except Exception as exc:               # NATS trouble: same recovery
                self._stalled_lag()
                self.backoff = min(30.0, max(1.0, self.backoff * 2))
                log("ingest.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:300]}", backoff_s=self.backoff)
                self.unsubscribe()
                stop.wait(self.backoff)
        self.unsubscribe()
