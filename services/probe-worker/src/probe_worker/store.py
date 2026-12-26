"""ProbeStore: the `Store` methods that `ProcessWorker` and `MonitorManager` call, publishing to NATS instead of SQLite (design 3).

Every method returns at once (the Bus queues are bounded and drop the oldest entry): a slow bus can never back up the child's pipe, which is
what a slow SQLite commit does in legacy. Only `set_capture_meta` does network I/O (2 s), exactly where legacy did a synchronous write.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from streamscope.store import Store

from . import PRODUCER_PREFIX
from .bus import Bus
from .clients import CatalogClient
from .log import log

NETWORK_COLUMNS = Store.NETWORK_COLUMNS
ROW_FIXED = ("bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss", "pcr_interval_max_ms")


@dataclass
class Identity:
    source_id: str
    cr_name: str
    pod: str
    node: str
    pod_uid: str
    version: str
    shadow: bool = True
    active: bool = True
    boot: str = field(default_factory=lambda: str(uuid.uuid4()))

    @property
    def producer(self) -> str:
        return f"{PRODUCER_PREFIX}@{self.version}"


def clean(value: Any) -> Any:
    """JSON-safe copy: non-finite floats become null (SQLite stores them as NULL too)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    return value


def project_row(sample: dict[str, Any]) -> dict[str, Any]:
    """Exactly what `Store.metric` persists: the fixed columns, NETWORK_COLUMNS (each `sample.get(c, network.get(c))`) and `ses_flags`.
    A KeyError on a missing fixed column is raised as in legacy (the supervisor records it in `telemetry_error`)."""
    net = sample.get("network") or {}
    row: dict[str, Any] = {"ts": sample.get("sampled_at", time.time())}
    for name in ROW_FIXED:
        row[name] = sample[name]
    for name in NETWORK_COLUMNS:
        row[name] = sample.get(name, net.get(name))
    row["ses_flags"] = sample.get("ses_flags")          # 2.2.0, nullable; an older metrics writer ignores it
    return row


def dumps(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":"), default=str, allow_nan=False).encode()


class ProbeStore:
    def __init__(self, bus: Bus, ident: Identity, catalog: CatalogClient | None = None) -> None:
        self.bus, self.ident, self.catalog = bus, ident, catalog
        self._seq = {"s": 0, "p": 0}
        self._lock = threading.Lock()
        self.meta_failures = 0
        self.origin_failures = 0
        self.suppressed_events = 0                         # alarms/SCTE-35 not published because this probe is not active
        self.status_provider: Any = None                   # () -> worker status text, set by the runtime

    def _status(self) -> str:
        try:
            return str(self.status_provider()) if self.status_provider else "running"
        except Exception:                                   # noqa: BLE001
            return "unknown"

    # ------------------------------------------------------------------ envelope
    def common(self, origin: str = "probe") -> dict[str, Any]:
        i = self.ident
        return {"origin": origin, "shadow": i.shadow, "active": i.active, "pod": i.pod, "node": i.node, "boot": i.boot,
                "producer": i.producer}

    def _envelope(self, schema: str, ts: float, data: dict[str, Any], event_id: str | None = None) -> dict[str, Any]:
        return {"schema": schema, "v": 1, "id": event_id or str(uuid.uuid4()), "ts": ts, "source_id": self.ident.source_id,
                "producer": self.ident.producer, "data": data}

    def _headers(self, msg_id: str) -> dict[str, str]:
        return {"Nats-Msg-Id": msg_id, "Si-Shadow": "true" if self.ident.shadow else "false"}

    def _next(self, kind: str) -> int:
        with self._lock:
            self._seq[kind] += 1
            return self._seq[kind]

    # ------------------------------------------------------------------ Store methods
    def metric(self, stream_id: str, sample: dict[str, Any]) -> None:
        row = project_row(sample)
        seq = self._next("s")
        data = {**self.common(), "seq": seq, "status": self._status(), "row": clean(row),
                "srt": clean(sample.get("srt")) if sample.get("srt") else None, "publisher_drops": self.bus.drops}
        msg_id = f"probe/{self.ident.cr_name}/{self.ident.boot}/s/{seq}"
        env = self._envelope("si.telemetry.sample", row["ts"], data)
        self.bus.publish_nowait("fast", f"si.v1.telemetry.sample.{stream_id}", dumps(env), self._headers(msg_id))

    def pid_metrics(self, stream_id: str, ts: float, rates: dict[int, float]) -> None:
        seq = self._next("p")
        data = {**self.common(), "ts": ts, "rates": {str(pid): clean(rate) for pid, rate in rates.items()}}
        msg_id = f"probe/{self.ident.cr_name}/{self.ident.boot}/p/{seq}"
        env = self._envelope("si.telemetry.pid", ts, data)
        self.bus.publish_nowait("fast", f"si.v1.telemetry.pid.{stream_id}", dumps(env), self._headers(msg_id))

    def alarm(self, stream_id: str, priority: int, code: str, message: str, pid: int | None = None,
              value: float | int | None = None, timestamp: float | None = None) -> None:
        if not self.ident.active:
            self.suppressed_events += 1
            return
        ts = timestamp if timestamp is not None else time.time()
        data = {**self.common(), "priority": priority, "code": code, "message": message, "pid": pid, "value": clean(value),
                "acknowledged": 0}
        env = self._envelope("si.alarm.raised", ts, data)
        self.bus.publish_nowait("event", "si.v1.alarm.raised", dumps(env), self._headers(env["id"]))

    def scte35(self, stream_id: str, event: dict[str, Any]) -> None:
        if not self.ident.active:
            self.suppressed_events += 1
            return
        ts = event.get("timestamp", time.time())
        data = {**self.common("live"), "event": clean(event)}
        env = self._envelope("si.scte35.event", ts, data)
        self.bus.publish_nowait("event", "si.v1.scte35.event", dumps(env), self._headers(env["id"]))

    def set_capture_meta(self, path: str, title: str, reference: str, description: str, source: str | None = None) -> dict[str, Any]:
        """media-catalog `PUT /v1/files/meta`. RAISES on failure (the supervisor's trigger path records it in telemetry_error as
        legacy does); ProbeManager wraps this with `SafeMeta` for the command path."""
        if self.catalog is None:
            raise OSError("PROBE_CATALOG_URL is empty")
        return self.catalog.put_meta(path, title, reference, description, source or "")

    def update_media_meta(self, path: str, fields: dict[str, Any]) -> None:
        """What `MonitorManager._write_origin` and `ProcessWorker.write_origin` call (cycle 30): only `origin` is ever written, through
        media-catalog `PUT /v1/files/meta`. NEVER raises: an origin that cannot be stored must not fail a capture (the file name suffix
        still groups the files); it is logged as `origin.write_failed` and counted (`origin_failures`)."""
        try:
            if set(fields) != {"origin"}:
                raise ValueError("only origin can be written")
            if self.catalog is None:
                raise OSError("PROBE_CATALOG_URL is empty")
            if not os.path.exists(path):                    # a rolled-back member: do not resurrect a catalog row for a deleted file
                return
            self.catalog.put_origin(path, fields["origin"])
        except Exception as exc:                            # noqa: BLE001
            self.origin_failures += 1
            log("origin.write_failed", level="warning", error=type(exc).__name__)

    def delete_file_meta(self, path: str) -> None:
        """Best effort catalog cleanup after a group-start rollback."""
        try:
            if self.catalog is not None:
                self.catalog.delete_file(path)
        except Exception as exc:                            # noqa: BLE001
            log("rollback.catalog_failed", level="warning", error=type(exc).__name__)


class SafeMeta:
    """The store ProbeManager hands to the unbound MonitorManager methods: a metadata failure must not fail a capture or a recording
    (legacy's synchronous SQLite write could not fail this way). It logs `meta.write_failed` and counts `probe_meta_failures`."""

    def __init__(self, store: ProbeStore) -> None:
        self.store = store

    def set_capture_meta(self, path: str, title: str = "", reference: str = "", description: str = "", source: str | None = None) -> None:
        try:
            self.store.set_capture_meta(path, title, reference, description, source)
        except Exception as exc:                            # noqa: BLE001
            self.store.meta_failures += 1
            log("meta.write_failed", level="warning", error=type(exc).__name__)

    def update_media_meta(self, path: str, fields: dict[str, Any]) -> None:
        self.store.update_media_meta(path, fields)             # already failure-proof

    def delete_file_meta(self, path: str) -> None:
        self.store.delete_file_meta(path)
