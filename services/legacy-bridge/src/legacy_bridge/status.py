"""1.3.0 (cycle 10), `BRIDGE_TABLES=status`: poll legacy-core `GET /api/status` every 2 s and keep one KV entry per source in bucket SOURCE_STATE (key = the LiveSource
CR name, `engine_hint: legacy`), plus a heartbeat `{polled_at, ok, count, error}` at SI_LEGACY_BRIDGE/status that is written on every poll, also a failed one.
Consumers: notification-service (input-down watch), later source-controller and health. Design: docs/design/cycle10-notification-service.md sections 3 and 4.

* A source whose CR carries `streaminsight.io/record=probe` (with `engine=probe`) is SKIPPED: its probe pod writes that key (state.kv.schema.json). The CR list is read every
  10 s with a read-only Role; consumers also filter by `engine_hint`, so the up-to-10-second window around a flip is harmless. Until the first successful CR list nothing is
  written (fail closed: a legacy entry must never overwrite a probe's), and the heartbeat says ok=false.
* The value is the legacy `/api/status` item (it excludes passphrases through `public_config`) plus origin / engine_hint / polled_at / producer, capped at 64 KiB like the
  probe's (metrics.pid_packets, metrics.pes_timing and pid_names dropped, `truncated: true`; as a last resort `metrics` is dropped).
* cycle 23 C3: when a value is capped, the dropped per-PID detail (metrics.pid_packets, metrics.pes_timing, pid_names) is written to
  KV <detail_bucket>/<CR name> (BRIDGE_DETAIL_BUCKET, default SOURCE_DETAIL; "" = off) and the capped value points to it with
  `detail: {bucket, key, published_at}` (published_at = polled_at), the same contract as the probe (detail.kv.schema.json).
  A failed detail write (bucket missing) is counted and never fails the pass.
* No SQLite, no cursor: a restart simply polls again. The /status endpoint and the liveness rules of the other bridge modes apply (a failed poll still counts as progress)."""
from __future__ import annotations

import hashlib
import json
import re
import ssl
import threading
import time
import urllib.request
from typing import Any, Callable, Protocol

from .config import Config
from .log import log
from .metrics import Metrics

A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
DROP_FIRST = (("metrics", "pid_packets"), ("metrics", "pes_timing"), ("pid_names",))
DETAIL_MAX_BYTES = 900 * 1024


def cr_name(source_id: str) -> str:
    """A COPY of source_registry.crmap.cr_name (a unit test asserts equality with the original)."""
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", source_id.lower())).strip("-")[:40].strip("-")
    return f"ls-{slug + '-' if slug else ''}{hashlib.sha256(source_id.encode()).hexdigest()[:10]}"


class StatusSource(Protocol):
    def fetch(self) -> list[dict[str, Any]]: ...


class CrSource(Protocol):
    def probe_records(self) -> set[str]: ...


class KvPublisher(Protocol):
    def kv_put(self, bucket: str, key: str, value: bytes) -> None: ...


class LegacyStatus:
    def __init__(self, url: str, timeout: float = 3.0) -> None:
        self.url, self.timeout = url, timeout

    def fetch(self) -> list[dict[str, Any]]:
        req = urllib.request.Request(self.url, headers={"Accept": "application/json", "User-Agent": "legacy-bridge-status"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.loads(r.read())
        streams = data["streams"]
        if not isinstance(streams, list):
            raise ValueError("streams is not a list")
        return streams


class KubeCrs:
    """Read-only LiveSource list through the in-cluster REST API (stdlib only: the bridge image has no kubernetes client)."""

    TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    CA = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

    def __init__(self, namespace: str, host: str = "kubernetes.default.svc", timeout: float = 5.0) -> None:
        self.namespace, self.host, self.timeout = namespace, host, timeout

    def probe_records(self) -> set[str]:
        with open(self.TOKEN) as handle:
            token = handle.read().strip()
        url = f"https://{self.host}/apis/streaminsight.io/v1alpha1/namespaces/{self.namespace}/livesources"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout, context=ssl.create_default_context(cafile=self.CA)) as r:
            items = json.loads(r.read()).get("items", [])
        return {i["metadata"]["name"] for i in items
                if ((i.get("metadata") or {}).get("annotations") or {}).get(A_RECORD) == "probe" and ((i.get("metadata") or {}).get("annotations") or {}).get(A_ENGINE) == "probe"}


def detail_value(value: dict[str, Any], name: str, published_at: float) -> bytes | None:
    """The per-PID detail of an over-size value (probe contract, detail.kv.schema.json), or None when even that is too big."""
    metrics = value.get("metrics") if isinstance(value.get("metrics"), dict) else {}
    doc = {"cr_name": name, "published_at": published_at, "pid_names": value.get("pid_names"),
           "metrics": {k: metrics[k] for k in ("pid_packets", "pes_timing") if isinstance(metrics.get(k), dict)}}
    raw = json.dumps(doc, separators=(",", ":")).encode()
    if len(raw) > DETAIL_MAX_BYTES:
        doc["metrics"].pop("pes_timing", None)
        doc["truncated"] = True
        raw = json.dumps(doc, separators=(",", ":")).encode()
    return raw if len(raw) <= DETAIL_MAX_BYTES else None


def cap_value(value: dict[str, Any], limit: int, detail: dict[str, Any] | None = None) -> bytes:
    raw = json.dumps(value, separators=(",", ":")).encode()
    if len(raw) <= limit:
        return raw
    value = json.loads(raw)
    if detail is not None:
        value["detail"] = detail
    for path in DROP_FIRST:
        node: Any = value
        for key in path[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(path[-1], None)
    value["truncated"] = True
    raw = json.dumps(value, separators=(",", ":")).encode()
    if len(raw) > limit:
        value.pop("metrics", None)
        raw = json.dumps(value, separators=(",", ":")).encode()
    return raw


class StatusBridge:
    def __init__(self, cfg: Config, io: KvPublisher, source: StatusSource, crs: CrSource, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.io, self.source, self.crs = cfg, io, source, crs
        self.metrics = metrics or Metrics("bridge_")
        self.clock = clock
        self.producer = f"legacy-bridge@{cfg.version}"
        self.skip: set[str] | None = None            # None until the first successful LiveSource list
        self.skip_at = 0.0
        self.last_pass_at = 0.0
        self.last_ok_at = 0.0
        self.last_error: str | None = None
        self.started_at = clock()
        self.published_total = 0
        self.last_count = 0
        self.skipped_probe = 0

    def _refresh_crs(self, now: float) -> None:
        if self.skip is not None and now - self.skip_at < self.cfg.cr_poll_s:
            return
        self.skip_at = now
        try:
            self.skip = self.crs.probe_records()
        except Exception as exc:                      # noqa: BLE001  (RBAC missing, API trouble): keep the last set, if any
            self.metrics.inc("cr_list_errors_total")
            log("status.cr_list_failed", level="warning", error=f"{type(exc).__name__}: {str(exc)[:150]}")

    def _heartbeat(self, now: float, ok: bool, count: int, error: str | None) -> None:
        body = json.dumps({"polled_at": now, "ok": ok, "count": count, "error": error, "producer": self.producer}, separators=(",", ":")).encode()
        self.io.kv_put(self.cfg.kv_bucket, self.cfg.kv_key, body)

    def run_pass(self) -> int:
        """One poll. Returns the number of entries written. Never raises for legacy/NATS trouble (recorded, retried at the next poll)."""
        now = self.clock()
        self.last_pass_at = now
        self._refresh_crs(now)
        written, error = 0, None
        try:
            items = self.source.fetch()
        except Exception as exc:                      # noqa: BLE001  (legacy-core down or slow)
            items, error = None, f"legacy status: {type(exc).__name__}: {str(exc)[:150]}"
        if items is not None and self.skip is None:
            items, error = None, "LiveSource list unavailable (no entry is written until it is)"
        try:
            if items is not None:
                skipped = 0
                for item in items:
                    sid = item.get("id") if isinstance(item, dict) else None
                    if not isinstance(sid, str) or not sid:
                        continue
                    name = cr_name(sid)
                    if name in (self.skip or set()):
                        skipped += 1
                        continue
                    value = {**item, "origin": "legacy", "engine_hint": "legacy", "polled_at": now, "producer": self.producer}
                    detail = None
                    if self.cfg.detail_bucket and len(json.dumps(value, separators=(",", ":"))) > self.cfg.value_max_bytes:
                        detail = detail_value(value, name, now)
                    pointer = {"bucket": self.cfg.detail_bucket, "key": name, "published_at": now} if detail else None
                    self.io.kv_put(self.cfg.state_bucket, name, cap_value(value, self.cfg.value_max_bytes, pointer))
                    written += 1
                    if detail:
                        try:
                            self.io.kv_put(self.cfg.detail_bucket, name, detail)
                            self.metrics.inc("detail_published_total")
                        except Exception as exc:      # noqa: BLE001  (bucket missing): the capped value is still there
                            self.metrics.inc("detail_errors_total")
                            log("status.detail_failed", level="warning", key=name, error=f"{type(exc).__name__}: {str(exc)[:150]}")
                self.skipped_probe = skipped
            self._heartbeat(now, error is None, written, error)
        except Exception as exc:                      # noqa: BLE001  (NATS down)
            self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            self.metrics.inc("pass_errors_total")
            log("status.publish_failed", level="warning", error=self.last_error)
            return written
        self.published_total += written
        self.last_count = written
        self.metrics.inc("published_total", written)
        self.metrics.set("sources", written)
        self.metrics.set("skipped_probe_sources", self.skipped_probe)
        if error is None:
            self.last_ok_at, self.last_error = self.clock(), None
        else:
            self.last_error = error
            self.metrics.inc("pass_errors_total")
            log("status.poll_failed", level="warning", error=error)
        return written

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            began = time.monotonic()
            self.run_pass()
            stop.wait(max(0.0, self.cfg.status_poll_s - (time.monotonic() - began)))

    def status(self) -> dict[str, Any]:
        return {"mode": "status", "last_pass_at": self.last_pass_at or None, "last_ok_at": self.last_ok_at or None, "last_error": self.last_error,
                "entries": self.last_count, "skipped_probe_sources": self.skipped_probe, "published_total": self.published_total, "version": self.cfg.version,
                "cr_list_ok": self.skip is not None}
