"""Latest KV state per (CR, pod uid), as the operator saw it (design 3, make-before-break readiness; 4.2 legacy bitrate; 4.5 recordings).

Two buckets: SOURCE_STATE_SHADOW (probe pods with PROBE_SHADOW=true) and SOURCE_STATE (record pods, and legacy's bridge-fed entries without
`engine_hint == probe`). Entries are small dicts (status, bitrate, recording, timestamps); the 64 KiB values are not kept.
"""
from __future__ import annotations

import threading
import time
from functools import wraps
from typing import Any, Callable, Mapping


def _locked(fn):
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class KvCache:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.by_cr: dict[str, dict[str, dict[str, Any]]] = {}     # cr -> pod_uid -> entry
        self.legacy: dict[str, tuple[float, float]] = {}          # cr -> (bitrate_bps, at)
        self._lock = threading.RLock()

    @_locked
    def put(self, bucket_is_shadow: bool, cr: str, value: Mapping[str, Any]) -> str:
        """Returns the pod uid ('' for a legacy entry)."""
        now = self.clock()
        if not isinstance(value.get("metrics") or {}, dict):
            value = {**value, "metrics": {}}
        if value.get("engine_hint") != "probe" and not value.get("pod_uid"):
            rate = (value.get("metrics") or {}).get("bitrate_bps")
            if isinstance(rate, (int, float)) and rate > 0:
                self.legacy[cr] = (float(rate), now)
            return ""
        uid = str(value.get("pod_uid", ""))
        entry = {"at": now, "status": value.get("status", ""), "shadow": bucket_is_shadow, "recording": bool(value.get("recording")),
                 "active": bool(value.get("active", True)), "boot": value.get("boot", ""), "published_at": value.get("published_at", 0.0),
                 "receiver_restarts": value.get("receiver_restarts", 0)}
        self.by_cr.setdefault(cr, {})[uid] = entry
        return uid

    @_locked
    def delete(self, cr: str, uid: str | None = None) -> None:
        if uid is None:
            self.by_cr.pop(cr, None)
        else:
            self.by_cr.get(cr, {}).pop(uid, None)

    @_locked
    def forget_cr(self, cr: str) -> None:
        self.by_cr.pop(cr, None)
        self.legacy.pop(cr, None)

    @_locked
    def get(self, cr: str, uid: str) -> dict[str, Any] | None:
        return self.by_cr.get(cr, {}).get(uid)

    @_locked
    def is_running(self, cr: str, uid: str, stale_s: float = 10.0) -> bool:
        entry = self.get(cr, uid)
        return bool(entry and entry["status"] == "running" and self.clock() - entry["at"] <= stale_s)

    @_locked
    def recording(self, cr: str) -> bool:
        return any(e["recording"] and self.clock() - e["at"] <= 30 for e in self.by_cr.get(cr, {}).values())

    @_locked
    def legacy_bitrate(self, cr: str, max_age_s: float = 300.0) -> float | None:
        item = self.legacy.get(cr)
        return item[0] if item and self.clock() - item[1] <= max_age_s else None

    @_locked
    def prune(self, live_crs: set[str]) -> None:
        for cr in [c for c in self.by_cr if c not in live_crs]:
            del self.by_cr[cr]
        for cr in [c for c in self.legacy if c not in live_crs]:
            del self.legacy[cr]
