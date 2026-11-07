"""Graceful shutdown: SIGTERM/SIGINT -> stop consuming, finish in-flight sends, hand the Lease back (cluster tests F-10 of cycle 13).

The lesson of source-controller 1.0.4: a framework that installs its own signal handlers AFTER ours (kopf's `loop.add_signal_handler`) replaces
them silently, the old leader then kept renewing for 11-14 s and the standby waited for the expiry. This service has no such framework today, but the
same defences are kept so that adding one (or a library that calls `signal.signal`) cannot break the hand-over:

* `install()` is idempotent and is called again once everything is running, and every 5 s by `Runtime.watch_signals` (it logs when it finds the
  handler replaced);
* the shutdown is also triggered when the dispatcher or the Lease loop ends for any reason;
* `trigger` is idempotent and thread safe, and returns at once: the drain and the Lease release run on their own thread.
"""
from __future__ import annotations

import signal
import threading
import time
from typing import Callable

from .log import log


class Shutdown:
    def __init__(self, stop: threading.Event, drain: Callable[[], None]) -> None:
        self.stop, self.drain = stop, drain
        self._lock = threading.Lock()
        self.triggered_at: float | None = None
        self.finished_at: float | None = None
        self.done = threading.Event()
        self._handler = self._on_signal

    def trigger(self, reason: str) -> None:
        with self._lock:
            if self.triggered_at is not None:
                return
            self.triggered_at = time.monotonic()
        log("signal.received", reason=reason)
        self.stop.set()
        threading.Thread(target=self._run, name="shutdown", daemon=True).start()

    def _run(self) -> None:
        try:
            self.drain()
        except Exception as exc:                                   # noqa: BLE001
            log("shutdown.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        finally:
            self.finished_at = time.monotonic()
            log("shutdown.done", seconds=round(self.finished_at - (self.triggered_at or self.finished_at), 3))
            self.done.set()

    def _on_signal(self, signum: int, _frame: object) -> None:
        self.trigger(signal.Signals(signum).name)

    def install(self) -> bool:
        """(Re)install the handlers. Must run on the main thread. Returns True when a foreign handler had replaced ours."""
        replaced = False
        for sig in (signal.SIGTERM, signal.SIGINT):
            current = signal.getsignal(sig)
            if current is not self._handler and current not in (signal.SIG_DFL, signal.default_int_handler, None):
                replaced = True
            signal.signal(sig, self._handler)
        return replaced

    def handlers_intact(self) -> bool:
        return all(signal.getsignal(sig) is self._handler for sig in (signal.SIGTERM, signal.SIGINT))
