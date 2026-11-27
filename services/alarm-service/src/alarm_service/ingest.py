"""Ingest: ONE ordered JetStream consumer on si.v1.alarm.> applies `raised` and `sync` events to PostgreSQL in stream order.

`last_seq` lives in PostgreSQL, in the same transaction as the rows (store.apply_batch), so the database is the only cursor:
ordered consumers use AckPolicy.NONE, a restart resubscribes from last_seq + 1, and redelivery is harmless (seq <= last_seq is
skipped; the (id, ts) upsert is a no-op). Design: docs/design/cycle7-bridge-alarms.md section 3.3.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import psycopg

from .antientropy import AntiEntropy
from .config import Config
from .log import log
from .metrics import Metrics
from .store import LEGACY_KEYS, PgStore

PRUNE_EVERY_S = 3600.0
STATUS_EVERY_S = 5.0
RESYNC_POLL_S = 5.0


@dataclass(frozen=True)
class Delivered:
    subject: str
    seq: int
    data: bytes


@dataclass(frozen=True)
class StreamInfo:
    first_seq: int
    last_seq: int


class Source(Protocol):
    def stream_info(self) -> StreamInfo: ...
    def start(self, from_seq: int) -> None: ...
    def stop(self) -> None: ...
    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]: ...
    def pending(self) -> int: ...
    def request(self, subject: str, payload: bytes, timeout: float) -> bytes: ...


class BadEvent(ValueError):
    pass


def _num(value: Any, name: str, nullable: bool = False) -> Any:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadEvent(f"{name} must be a number")
    return float(value) if not isinstance(value, int) else value


def decode(d: Delivered, floor_ts: float) -> dict[str, Any] | None:
    """Delivered message -> op for PgStore.apply_batch, or None for subjects this service ignores (recorded, acked).
    Raises BadEvent for a malformed event (the caller logs, counts and skips it: a poison message must not block the stream)."""
    kind = d.subject.rsplit(".", 1)[-1]
    if kind not in ("raised", "sync"):
        return None
    try:
        env = json.loads(d.data)
    except ValueError as exc:
        raise BadEvent(f"bad JSON: {exc}") from exc
    if not isinstance(env, dict) or env.get("v") != 1 or not isinstance(env.get("data"), dict):
        raise BadEvent("unsupported envelope")
    data = env["data"]
    if kind == "raised":
        if env.get("schema") != "si.alarm.raised":
            raise BadEvent("schema must be si.alarm.raised")
        if data.get("shadow") is True:
            return {"op": "shadow", "seq": d.seq}
        row = {"ts": _num(env.get("ts"), "ts"), "stream_id": env.get("source_id"), "priority": data.get("priority"),
               "code": data.get("code"), "message": data.get("message"), "pid": data.get("pid"),
               "value": _num(data.get("value"), "value", nullable=True)}
        if not isinstance(row["stream_id"], str) or not isinstance(row["code"], str) or not isinstance(row["message"], str) \
                or type(row["priority"]) is not int or (row["pid"] is not None and type(row["pid"]) is not int):
            raise BadEvent("stream_id/code/message must be strings, priority and pid integers")
        try:
            event_id = str(uuid.UUID(str(env.get("id"))))
        except ValueError as exc:
            raise BadEvent("id must be a UUID") from exc
        if data.get("origin") == "legacy":
            if type(data.get("legacy_id")) is not int or data["legacy_id"] < 1:
                raise BadEvent("legacy_id must be a positive integer")
            if row["ts"] < floor_ts:
                return {"op": "stale", "seq": d.seq}
            return {"op": "legacy", "seq": d.seq, "row": {"id": data["legacy_id"], **row}, "event_id": event_id}
        if data.get("origin") == "probe":
            return {"op": "probe", "seq": d.seq, "row": row, "event_id": event_id}
        raise BadEvent("origin must be legacy or probe")
    # sync
    if env.get("schema") != "si.alarm.sync" or data.get("origin") != "legacy":
        raise BadEvent("schema must be si.alarm.sync with origin legacy")
    for name in ("from_id", "to_id", "upto_id"):
        if type(data.get(name)) is not int:
            raise BadEvent(f"{name} must be an integer")
    rows = []
    for raw in data.get("rows") or []:
        if not isinstance(raw, list) or len(raw) < len(LEGACY_KEYS):
            raise BadEvent("sync rows must be 9-element arrays")
        r = dict(zip(LEGACY_KEYS, raw))
        if type(r["id"]) is not int or not isinstance(r["stream_id"], str) or not isinstance(r["code"], str) \
                or not isinstance(r["message"], str) or type(r["priority"]) is not int:
            raise BadEvent("malformed sync row")
        r["ts"] = _num(r["ts"], "ts")
        r["value"] = _num(r["value"], "value", nullable=True)
        rows.append({k: r[k] for k in ("id", "ts", "stream_id", "priority", "code", "message", "pid", "value")})
    return {"op": "sync", "seq": d.seq, "rows": rows, "from_id": data["from_id"], "to_id": data["to_id"], "upto_id": data["upto_id"],
            "floor_ts": _num(data.get("floor_ts"), "floor_ts"), "window_start_ts": data.get("window_start_ts"),
            "request_id": data.get("request_id")}


class Ingest:
    def __init__(self, cfg: Config, store: PgStore, source: Source, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.source = cfg, store, source
        self.metrics = metrics or Metrics("alarms_")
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

    # ------------------------------------------------------------------ (re)subscription
    def subscribe(self) -> None:
        self.last_seq = self.store.last_seq()
        info = self.source.stream_info()
        if self.last_seq > info.last_seq:
            # the stream was recreated: our cursor is ahead of it
            log("ingest.stream_reset", level="warning", last_seq=self.last_seq, stream_last_seq=info.last_seq)
            self.last_seq = max(info.first_seq - 1, 0)
            self.store.set_last_seq(self.last_seq)
            self.force_resync.set()
        self.gap_check = info.first_seq > self.last_seq + 1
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
                # messages were evicted by the stream limits while the service was down
                log("ingest.gap", level="warning", expected=self.last_seq + 1, got=batch[0].seq)
                self.metrics.inc("ingest_gaps_total")
                self.force_resync.set()
        now = self.clock()
        floor = now - self.cfg.retention_days * 86400
        ops: list[dict[str, Any]] = []
        for d in batch:
            try:
                op = decode(d, floor)
            except BadEvent as exc:
                self.metrics.inc("events_rejected_total")
                log("ingest.bad_event", level="warning", seq=d.seq, subject=d.subject, error=str(exc)[:200])
                continue
            if op is not None:
                ops.append(op)
        result = self.store.apply_batch(ops, batch[-1].seq, self.cfg.publish_recorded)
        self.last_seq = result.last_seq
        self.last_progress = self.clock()
        self._count(ops, result, now)
        return len(batch)

    def _count(self, ops: list[dict[str, Any]], result: Any, now: float) -> None:
        m = self.metrics
        m.inc("rows_inserted_total", result.inserted)
        m.inc("rows_replaced_total", result.replaced)
        m.inc("rows_noop_total", result.noop)
        m.inc("probe_rows_inserted_total", result.probe_inserted)
        m.inc("sync_upserted_total", result.sync_upserted)
        m.inc("sync_deleted_total", result.sync_deleted)
        m.inc("shadow_events_total", sum(1 for o in ops if o["op"] == "shadow"))
        m.inc("stale_events_total", sum(1 for o in ops if o["op"] == "stale"))
        syncs = [o for o in ops if o["op"] == "sync"]
        if syncs:
            m.inc("sync_messages_total", len(syncs))
            if result.sync_upserted or result.sync_deleted:
                self.synced_changed += len(syncs)
                log("ingest.sync_applied", upserted=result.sync_upserted, deleted=result.sync_deleted, messages=len(syncs))
        for op in ops:
            if op["op"] in ("legacy", "probe"):
                m.observe("ingest_received_minus_ts_seconds", max(0.0, now - op["row"]["ts"]))
                self.last_applied_ts = op["row"]["ts"]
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
                log("alarms.pruned", count=pruned)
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
            log("alarms.counts_refreshed", **{k: v for k, v in out.items() if k != "ranges"})
        except psycopg.Error as exc:                            # never stop the ingest for the report counts
            log("alarms.counts_failed", level="warning", error=str(exc).strip()[:200])

    def publish_status(self) -> None:
        info = self.source.stream_info()
        self.lag_messages = max(0, self.source.pending())
        lag_s = max(0.0, self.clock() - self.last_applied_ts) if self.last_applied_ts and self.lag_messages else 0.0
        self.metrics.set("ingest_lag_messages", self.lag_messages)
        self.metrics.set("ingest_lag_seconds", lag_s)
        self.store.set_meta("ingest_status", json.dumps({
            "stream_last_seq": info.last_seq, "ingest_lag_messages": self.lag_messages, "ingest_lag_s": round(lag_s, 3),
            "updated": self.clock(), "mismatched_blocks": self.metrics.gauges.get("antientropy_mismatched_blocks", 0)}))

    # ------------------------------------------------------------------ loop
    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.step()
                self.housekeeping()
                self.db_ok, self.backoff = True, 0.0
            except psycopg.Error as exc:
                self.db_ok = False
                self.backoff = min(30.0, max(1.0, self.backoff * 2))
                log("ingest.db_error", level="error", error=str(exc).strip()[:300], backoff_s=self.backoff)
                self.unsubscribe()                 # resubscribe from the stored last_seq + 1
                stop.wait(self.backoff)
            except Exception as exc:               # NATS trouble: same recovery
                self.backoff = min(30.0, max(1.0, self.backoff * 2))
                log("ingest.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:300]}", backoff_s=self.backoff)
                self.unsubscribe()
                stop.wait(self.backoff)
        self.unsubscribe()


Json = Any
