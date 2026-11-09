"""Display timezone for message text that contains a formatted time (HOST_REBOOT only today; design 4.5). Source: notification-service
`GET /v1/notifications/settings` -> `timezone.effective`, cached 60 s; unreachable -> the last known value -> HS_SERVER_TIMEZONE -> UTC."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import httpc


class TimezoneProvider:
    def __init__(self, base_url: str, server_timezone: str, clock: Callable[[], float] = time.time, ttl_s: float = 60.0,
                 fetch: Callable[[str, str, float], Any] | None = None) -> None:
        self.base, self.server_timezone, self.clock, self.ttl_s = base_url, server_timezone, clock, ttl_s
        self.fetch = fetch or (lambda b, p, t: httpc.get_json(b, p, t))
        self._lock = threading.Lock()
        self.last: str | None = None
        self.fetched_at = 0.0
        self.source = "server"

    def _try(self, name: str | None) -> ZoneInfo | None:
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return None

    def zone(self) -> ZoneInfo:
        now = self.clock()
        with self._lock:
            stale = now - self.fetched_at >= self.ttl_s
            if stale:
                self.fetched_at = now                              # one try per TTL, also when it fails (a down notifier must not slow every call)
        if stale and self.base:
            try:
                doc = self.fetch(self.base, "/v1/notifications/settings", 2.0)
                effective = ((doc or {}).get("timezone") or {}).get("effective")
                if self._try(effective):
                    with self._lock:
                        self.last, self.source = effective, "notification-service"
            except (httpc.Unavailable, AttributeError, TypeError):
                pass
        with self._lock:
            last = self.last
        z = self._try(last)
        if z:
            return z
        self.source = "server"
        return self._try(self.server_timezone) or ZoneInfo("UTC")
