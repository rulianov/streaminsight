"""Graceful shutdown: SIGTERM/SIGINT -> stop the work AND give the Lease back within about a second (cluster test F-10).

kopf installs its own SIGINT/SIGTERM handlers with `loop.add_signal_handler` while it spawns its tasks (kopf/_core/reactor/running.py), which REPLACES any handler installed earlier:
the 1.0.3 handler never ran, the old leader renewed the Lease for another 11 s and the standby waited for the expiry. So the handler is installed (again) AFTER kopf is up, and the
coordinator is also triggered when the kopf task ends for any reason. `trigger` is idempotent and thread safe.
"""
from __future__ import annotations

import asyncio
import signal
import threading
import time
from typing import Callable

from .log import log


class Shutdown:
    def __init__(self, stop: asyncio.Event, release: Callable[[], None]) -> None:
        self.stop, self.release = stop, release
        self._lock = threading.Lock()
        self.triggered_at: float | None = None
        self.released_at: float | None = None

    def trigger(self, reason: str) -> None:
        with self._lock:
            if self.triggered_at is not None:
                return
            self.triggered_at = time.monotonic()
        log("signal.received", reason=reason)
        self.stop.set()
        threading.Thread(target=self._release, name="lease-release", daemon=True).start()

    def _release(self) -> None:
        ok: object = False
        try:
            ok = self.release()
        finally:
            self.released_at = time.monotonic()
            log("shutdown.release_done", ok=ok, seconds=round(self.released_at - (self.triggered_at or self.released_at), 3))

    def install(self, loop: asyncio.AbstractEventLoop) -> None:
        """(Re)install on the running loop; call again after anything else (kopf) may have replaced the handlers."""
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.trigger, sig.name)
