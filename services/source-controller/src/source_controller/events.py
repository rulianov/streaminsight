"""Kubernetes Events about a LiveSource (events.k8s.io/v1), rate limited per (CR, reason) and in total (design 6, 9). Failures are logged and
swallowed: an Event must never fail a reconcile."""
from __future__ import annotations

import datetime as dt
import time
from typing import Any, Callable

from . import consts as C
from .kube import Kube
from .limiter import EventLimiter
from .log import log
from .metrics import Metrics

REASONS = {"Created": "Normal", "Replaced": "Normal", "Resized": "Normal", "ResizeDeferred": "Warning", "ResizeInfeasible": "Warning",
           "OOM": "Warning", "Unschedulable": "Warning", "CapReached": "Warning"}


class Recorder:
    def __init__(self, kube: Kube, namespace: str, identity: str, per_key_s: float, rate: float, metrics: Metrics,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.kube, self.ns, self.identity, self.metrics = kube, namespace, identity, metrics
        self.limiter = EventLimiter(per_key_s, rate, clock)

    def emit(self, cr: dict[str, Any], reason: str, note: str) -> bool:
        meta = cr["metadata"]
        if not self.limiter.allow(meta["name"], reason):
            return False
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        body = {"apiVersion": "events.k8s.io/v1", "kind": "Event", "metadata": {"generateName": f"{meta['name']}-", "namespace": self.ns},
                "eventTime": now, "reportingController": "streaminsight.io/source-controller", "reportingInstance": self.identity,
                "action": reason, "reason": reason, "type": REASONS.get(reason, "Normal"), "note": note[:1000],
                "regarding": {"apiVersion": C.API_VERSION, "kind": C.KIND, "name": meta["name"], "namespace": self.ns, "uid": meta.get("uid", "")}}
        try:
            self.kube.create_event(self.ns, body)
            self.metrics.inc("si_api_writes_total", resource="events", verb="create")
            return True
        except Exception as exc:                                  # noqa: BLE001
            log("event.failed", level="warning", reason=reason, error=type(exc).__name__, detail=str(exc)[:1500])
            return False
