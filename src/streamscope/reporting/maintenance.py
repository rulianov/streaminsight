"""The maintenance calendar as messages and status see it (2.3.0, docs/design/product-implementation-plan.md 4.1).

The windows and input sets stay documents of the report store; reports use them in `compute`. Here: is a channel inside a
window now, and until when. `Cached` reads them in the single application; `Feed` is what notification-service and
health-service use: a copy of report-service's, refreshed every 30 s. A calendar that was never read plans nothing, so
messages are sent.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from typing import Any, Callable

from .compute import maintenance_spans

HORIZON_S = 32 * 86400          # longer than the longest one-off window
MAX_BYTES = 1 << 22
LOG = logging.getLogger("streamscope.maintenance")


class Calendar:
    def __init__(self, windows: list[dict[str, Any]], sets: list[dict[str, Any]]) -> None:
        members = {s.get("id"): set(s.get("inputs") or []) for s in sets if isinstance(s, dict)}
        self.windows: list[tuple[dict[str, Any], bool, set[str]]] = []
        for window in windows:
            try:
                scope = window.get("scope") or {}
                ids = set(scope.get("inputs") or [])
                for set_id in scope.get("sets") or []:
                    ids |= members.get(set_id, set())
                self.windows.append((window, bool(scope.get("all")), ids))
            except (AttributeError, TypeError):
                LOG.warning("a maintenance window is unreadable; it is ignored")
        self._expanded: tuple[float, list[list[tuple[float, float]]]] | None = None

    def _spans(self, now: float) -> list[list[tuple[float, float]]]:
        """Each window's occurrences from the start of this hour on; computed once an hour."""
        base = now - now % 3600
        cached = self._expanded
        if cached is None or cached[0] != base:
            spans = []
            for window, _all, _ids in self.windows:
                try:
                    spans.append(maintenance_spans([{**window, "scope": {"all": True}}], "", {}, base, base + HORIZON_S))
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    LOG.warning("a maintenance window is unreadable; it is ignored")
                    spans.append([])
            self._expanded = cached = (base, spans)
        return cached[1]

    def planned(self, stream_id: str, now: float) -> dict[str, Any] | None:
        """{"name", "until"} while the channel is inside a window; windows that touch or overlap count as one."""
        spans = sorted((start, end, str(window.get("name") or "Maintenance"))
                       for (window, everyone, ids), occurrences in zip(self.windows, self._spans(now))
                       if everyone or stream_id in ids
                       for start, end in occurrences)
        current = next((span for span in spans if span[0] <= now < span[1]), None)
        if current is None:
            return None
        until = current[1]
        for start, end, _name in spans:
            if start <= until < end:
                until = end
        return {"name": current[2], "until": until}


class Cached:
    """A calendar over `load() -> (windows, sets)`, read again after `ttl_s`. A failed read keeps the last copy."""

    def __init__(self, load: Callable[[], tuple[list, list]], ttl_s: float = 5.0) -> None:
        self.load, self.ttl_s = load, ttl_s
        self.calendar = Calendar([], [])
        self.read_at: float | None = None
        self.failed = False

    def refresh(self) -> bool:
        self.read_at = time.monotonic()
        try:
            self.calendar = Calendar(*self.load())
        except Exception as exc:  # noqa: BLE001 - messages and status must go on whatever the store or the network does
            if not self.failed:
                LOG.warning("cannot read the maintenance windows (%s); the last copy is used", type(exc).__name__)
            self.failed = True
            return False
        self.failed = False
        return True

    def invalidate(self) -> None:
        self.read_at = None

    def planned(self, stream_id: str, now: float) -> dict[str, Any] | None:
        if self.read_at is None or time.monotonic() - self.read_at >= self.ttl_s:
            self.refresh()
        return self.calendar.planned(stream_id, now)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def fetch(base_url: str, timeout: float = 5.0) -> tuple[list, list]:
    """(windows, sets) from report-service."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    out = []
    for kind in ("maintenance", "sets"):
        with opener.open(f"{base_url.rstrip('/')}/api/reports/{kind}", timeout=timeout) as response:
            items = json.loads(response.read(MAX_BYTES))[kind]
        if not isinstance(items, list):
            raise ValueError("not a list")
        out.append(items)
    return out[0], out[1]


class Feed(Cached):
    """report-service's calendar, read by a thread so that no request and no message waits for it."""

    def __init__(self, base_url: str, interval_s: float = 30.0) -> None:
        super().__init__(lambda: fetch(base_url))
        self.base_url, self.interval_s = base_url, interval_s
        self.stop_event = threading.Event()

    def start(self) -> None:
        if self.base_url:
            threading.Thread(target=self._run, name="maintenance", daemon=True).start()

    def stop(self) -> None:
        self.stop_event.set()

    def _run(self) -> None:
        while not self.stop_event.is_set():
            self.refresh()
            self.stop_event.wait(self.interval_s)

    def planned(self, stream_id: str, now: float) -> dict[str, Any] | None:
        return self.calendar.planned(stream_id, now)
