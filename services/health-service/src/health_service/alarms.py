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


class EpisodeSource:
    """The viewer episodes for /metrics/channels (2.6.0): one answer of ``/v1/alarms/episodes`` kept for a while, a failure too,
    so a scrape neither loads alarm-service nor waits for it every time."""

    def __init__(self, source: AlarmSource, ttl_s: float = 15.0, timeout_s: float = 0.8) -> None:
        self.source, self.ttl_s, self.timeout_s = source, ttl_s, timeout_s
        self._lock = threading.Lock()
        self._cache: tuple[float, list[dict[str, Any]] | None] | None = None

    def rows(self, query: str) -> list[dict[str, Any]] | None:
        """None when alarm-service cannot be read (or is older than 2.2.0, which has no episodes)."""
        now = self.source.clock()
        with self._lock:
            if self._cache and now - self._cache[0] < self.ttl_s:
                return self._cache[1]
            try:
                doc = self.source.fetch(self.source.base, f"/v1/alarms/episodes?{query}", self.timeout_s)
                rows = doc["rows"]
                if not isinstance(rows, list):
                    rows = None
            except (httpc.Unavailable, KeyError, TypeError):
                rows = None
            self._cache = (now, rows)
            return rows


class RemovedSource:
    """When an input id was last deleted, from metrics-service (2.6.0, /metrics/channels). Unreachable: the last answer."""

    def __init__(self, base_url: str, clock: Callable[[], float] = time.time, ttl_s: float = 15.0, timeout_s: float = 0.8,
                 fetch: Callable[[str, str, float], Any] | None = None) -> None:
        self.base, self.clock, self.ttl_s, self.timeout_s = base_url, clock, ttl_s, timeout_s
        self.fetch = fetch or (lambda b, p, t: httpc.get_json(b, p, t))
        self._lock = threading.Lock()
        self._at: float | None = None
        self._times: dict[str, float] = {}

    def times(self) -> dict[str, float]:
        if not self.base:
            return {}
        now = self.clock()
        with self._lock:
            if self._at is None or now - self._at >= self.ttl_s:
                try:
                    self._times = {str(k): float(v) for k, v in self.fetch(self.base, "/v1/admin/removed", self.timeout_s)["removed"].items()}
                except (httpc.Unavailable, KeyError, TypeError, ValueError, AttributeError):
                    pass
                self._at = now
            return self._times


def merge(events: list[dict[str, Any]], alarms: list[dict[str, Any]], limit: int = 500) -> list[dict[str, Any]]:
    """`sorted(merged, key=ts, reverse=True)[:limit]` of `Store.health_events` (a stable sort: own events first on equal ts, as legacy)."""
    return sorted([*events, *alarms], key=lambda item: item["ts"], reverse=True)[:limit]
