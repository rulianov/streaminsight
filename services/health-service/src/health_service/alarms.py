"""Receiver alarms merged into the health events (design 7.1): `store.health_events` merged host events with the alarms of 7 codes. The alarms now live in
alarm-service (`GET /v1/alarms?since=&codes=...`), cached 5 s; a failure gives events without them and the header `X-SI-Partial: alarm-service`."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from . import httpc

HEALTH_ALARMS = {
    "RECEIVER_RESTART": "critical",
    "RECEIVER_DROPS": "critical",
    "INPUT_FAILED": "critical",
    "RECEIVER_BACKLOG": "warning",
    "SRT_DROPPED": "warning",
    "RIST_LOST": "warning",
    "INPUT_RECONNECT": "warning",
}


class AlarmSource:
    def __init__(self, base_url: str, clock: Callable[[], float] = time.time, ttl_s: float = 5.0,
                 fetch: Callable[[str, str, float], Any] | None = None) -> None:
        self.base, self.clock, self.ttl_s = base_url, clock, ttl_s
        self.fetch = fetch or (lambda b, p, t: httpc.get_json(b, p, t))
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}

    def events(self, since: float, limit: int = 500) -> list[dict[str, Any]]:
        """Merged-shape rows `{ts, severity, source, code, message}` (raises httpc.Unavailable)."""
        key = int(since)
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self.ttl_s:
                return hit[1]
        path = f"/v1/alarms?since={since!r}&codes={','.join(HEALTH_ALARMS)}&limit={limit}"
        doc = self.fetch(self.base, path, 3.0)
        rows = doc.get("items") if isinstance(doc, dict) else doc
        out = [{"ts": r["ts"], "severity": HEALTH_ALARMS[r["code"]], "source": f"input {r['stream_id']}", "code": r["code"], "message": r["message"]}
               for r in rows or [] if r.get("code") in HEALTH_ALARMS]
        with self._lock:
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < 60}
            self._cache[key] = (now, out)
        return out


def merge(events: list[dict[str, Any]], alarms: list[dict[str, Any]], limit: int = 500) -> list[dict[str, Any]]:
    """`sorted(merged, key=ts, reverse=True)[:limit]` of `Store.health_events` (a stable sort: own events first on equal ts, as legacy)."""
    return sorted([*events, *alarms], key=lambda item: item["ts"], reverse=True)[:limit]
