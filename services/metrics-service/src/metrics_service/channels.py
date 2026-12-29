"""What metrics-service knows about channels, which it does not own: when an input id was deleted (told by source-registry,
kept in ``report_meta``) and which ids are configured (asked from source-registry)."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

from streamscope.reporting import channel_history

from .http_client import Unavailable
from .log import log

TTL_S = 10.0
TIMEOUT_S = 3.0


def removed(conn: Any) -> dict[str, float]:
    """``{input id: time of its last deletion}``."""
    rows = conn.execute("SELECT key, value FROM report_meta WHERE key LIKE %s", (channel_history.REMOVED_KEY + "%",)).fetchall()
    return channel_history.removal_times({r[0]: r[1] for r in rows})


def mark_removed(conn: Any, source_id: str, now: float) -> None:
    conn.execute("INSERT INTO report_meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                 (channel_history.REMOVED_KEY + source_id, float(now)))


class Registry:
    """The configured channels. None as an answer: it cannot be told (not configured or source-registry unreachable)."""

    def __init__(self, client: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self.client, self.clock = client, clock
        self.lock = threading.Lock()
        self._ids: tuple[float, set[str] | None] | None = None

    def _get(self, target: str) -> tuple[int, Any]:
        try:
            status, _, body = self.client.request("GET", target, read_timeout=TIMEOUT_S)
            return status, json.loads(body)
        except (Unavailable, ValueError) as exc:
            log("registry.unavailable", level="warning", error=str(exc)[:200])
            return 0, None

    def lookup(self, source_id: str) -> tuple[bool | None, str | None]:
        """``(configured, address)``; ``(None, None)`` when it cannot be told."""
        if self.client is None:
            return None, None
        status, doc = self._get(f"/v1/sources/{quote(source_id, safe='')}")
        if status == 200:
            url = doc.get("url") if isinstance(doc, dict) else None
            return True, url if isinstance(url, str) else None
        unknown = status == 404 and isinstance(doc, dict) and doc.get("error") == "unknown input"
        return False if unknown else None, None

    def known(self, source_id: str) -> bool | None:
        return self.lookup(source_id)[0]

    def ids(self) -> set[str] | None:
        if self.client is None:
            return None
        with self.lock:
            if self._ids is not None and self.clock() - self._ids[0] < TTL_S:
                return self._ids[1]
            status, doc = self._get("/v1/sources")
            try:
                ids = {str(item["id"]) for item in doc["sources"]} if status == 200 else None
            except (KeyError, TypeError):
                ids = None
            self._ids = (self.clock(), ids or None)          # an empty list is not believed: a cache not yet filled
            return self._ids[1]
