"""The InboxWatcher `relocate` hook in the cluster (cycle 21 inbox fix; the monolith passes `PqJobs.relocate`).

In the monolith one process holds the PQ queue lock, checks for a running comparison, moves the file and rewrites the jobs.
Here media-ingest owns the inbox files and pq-service owns the jobs, so the hook is three steps:

1. `POST <pq>/v1/relocate/check {path}`: a running comparison decodes the file -> FileInUse (the watcher keeps the file in
   state `in-use` and retries on a later scan; a manual move answers 400). pq-service unreachable -> FileInUse too: the
   file waits rather than moving under jobs that would then point to a missing path.
2. the move itself (the watcher's mover, unchanged).
3. `POST <pq>/v1/relocate {old, new}`: pq-service rewrites queued/finished/failed jobs and result files and records the
   old -> new map (`GET /v1/moved`, used by its submit and by media-inspector). A failed call is kept and retried every
   RETRY_S until it succeeds (the call is idempotent); the queue lives in memory, so a restart in that window loses it.

Known gap against the monolith: between steps 1 and 3 a queued comparison may be claimed by a worker and fail on the old
path (the monolith excludes that with its queue lock). The window is one rename on NFS.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from streamscope.pq_jobs import FileInUse

from .log import log

TIMEOUT_S = 5.0
RETRY_S = 30.0
UNAVAILABLE = "the picture-quality service is unavailable; the file is moved when it answers"


class PqRelocator:
    def __init__(self, url: str, timeout_s: float = TIMEOUT_S,
                 call: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        self.url = url.rstrip("/")
        self.timeout_s = timeout_s
        self.call = call or self._http
        self.pending: list[dict[str, str]] = []
        self.lock = threading.Lock()
        self.halt = threading.Event()

    def _http(self, path: str, body: dict[str, Any]) -> Any:
        request = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            return json.loads(response.read() or b"null")

    def __call__(self, old: Path, move: Callable[[], Path]) -> Path:
        if not self.url:                                   # no pq-service configured: move as before
            return Path(move())
        try:
            answer = self.call("/v1/relocate/check", {"path": str(old)})
        except (OSError, ValueError, urllib.error.URLError) as exc:
            log("inbox.relocate_check_failed", level="warning", path=str(old), error=str(exc)[:200])
            raise FileInUse(UNAVAILABLE) from None
        running = (answer or {}).get("running") or []
        if running:
            raise FileInUse((answer or {}).get("reason") or
                            f"used by the running picture-quality comparison {', '.join(running)}")
        new = Path(move()).resolve()
        self._rewrite({"old": str(Path(old).resolve()), "new": str(new)})
        return new

    def _rewrite(self, body: dict[str, str]) -> bool:
        try:
            answer = self.call("/v1/relocate", body)
            log("inbox.relocated", old=body["old"], new=body["new"], jobs=len((answer or {}).get("jobs") or []))
            return True
        except (OSError, ValueError, urllib.error.URLError) as exc:
            log("inbox.relocate_failed", level="warning", old=body["old"], error=str(exc)[:200])
            with self.lock:
                self.pending.append(body)
            return False

    def retry_pending(self) -> int:
        """Re-send failed rewrites (in order). Returns how many are still pending."""
        with self.lock:
            items, self.pending = self.pending, []
        for index, body in enumerate(items):
            try:
                self.call("/v1/relocate", body)
            except (OSError, ValueError, urllib.error.URLError):
                with self.lock:
                    self.pending[:0] = items[index:]
                break
        with self.lock:
            return len(self.pending)

    def start(self) -> None:
        def loop() -> None:
            while not self.halt.wait(RETRY_S):
                if self.pending:
                    self.retry_pending()
        threading.Thread(target=loop, name="pq-relocate-retry", daemon=True).start()


__all__ = ["PqRelocator", "FileInUse", "UNAVAILABLE"]
