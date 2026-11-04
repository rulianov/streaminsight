"""Heartbeat file and self-exit (design 0 "Health checks", 9.2).

The exec liveness probe only checks that `/run/si-probe/heartbeat` is younger than 60 s. This thread touches it every 5 s while every
progress check passes. When a check has failed continuously for `stall_s` (30 s) the process records why and exits non-zero, so the kubelet
restarts the container at once (the first restart is immediate) instead of waiting for two failed exec probes.
Checks: the legacy supervisor thread is alive and not stuck on a stale snapshot; the NATS loop thread ticks.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Callable

from .log import log
from .restart import record_exit

Check = Callable[[], "str | None"]       # returns None when healthy, else the reason


class Watchdog:
    def __init__(self, run_dir: str | Path, checks: dict[str, Check], stall_s: float = 30.0, period_s: float = 5.0,
                 clock: Callable[[], float] = time.monotonic, exit_fn: Callable[[int], None] = os._exit) -> None:
        self.run_dir = Path(run_dir)
        self.checks, self.stall_s, self.period_s = checks, stall_s, period_s
        self.clock, self.exit_fn = clock, exit_fn
        self._failing_since: dict[str, float] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="watchdog", daemon=True)
        self.beats = 0

    @property
    def heartbeat(self) -> Path:
        return self.run_dir / "heartbeat"

    def beat(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.heartbeat.touch()
        os.utime(self.heartbeat, None)
        self.beats += 1

    def check(self) -> str | None:
        """One pass. Touches the heartbeat when healthy; returns the stall reason (after calling exit_fn) when a check has been failing
        for `stall_s`."""
        now = self.clock()
        stalled: str | None = None
        for name, probe in self.checks.items():
            try:
                reason = probe()
            except Exception as exc:                          # noqa: BLE001  (a crashing check is a failing check)
                reason = f"check crashed ({type(exc).__name__})"
            if reason is None:
                self._failing_since.pop(name, None)
                continue
            since = self._failing_since.setdefault(name, now)
            if now - since >= self.stall_s and stalled is None:
                stalled = f"{name}: {reason} for {int(now - since)} s"
        if stalled is not None:
            log("watchdog.exit", level="error", reason=stalled)
            record_exit(self.run_dir, f"watchdog: {stalled}")
            self.exit_fn(3)
            return stalled
        if not self._failing_since:
            try:
                self.beat()
            except OSError:
                pass
        return None

    def _run(self) -> None:
        while not self._stop.wait(self.period_s):
            self.check()

    def start(self) -> None:
        try:
            self.beat()
        except OSError:
            pass
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
