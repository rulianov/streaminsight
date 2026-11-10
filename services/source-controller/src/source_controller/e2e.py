"""Cycle 14: CR event -> action done latency (`si_reconcile_e2e_seconds`).

`seen(name, generation)` is called for every LiveSource watch event; a new CR or a changed `metadata.generation` (a spec edit; the operator's own status patches
do not bump it) starts a timer for that CR unless one already runs. `finished(name)` is called when the reconcile pass that handled it returns and observes the
elapsed time once. Pure bookkeeping, thread safe, injected clock.
"""
from __future__ import annotations

import threading
import time
from typing import Callable

from .metrics import Metrics

E2E_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30, 60)


class E2eTracker:
    def __init__(self, metrics: Metrics, clock: Callable[[], float] = time.monotonic) -> None:
        self.metrics, self.clock = metrics, clock
        self._lock = threading.Lock()
        self._generation: dict[str, int | None] = {}
        self._started: dict[str, float] = {}

    def seen(self, name: str, generation: int | None) -> None:
        with self._lock:
            known = name in self._generation
            changed = self._generation.get(name) != generation
            self._generation[name] = generation
            if (not known or changed) and name not in self._started:
                self._started[name] = self.clock()

    def gone(self, name: str) -> None:
        with self._lock:
            self._generation.pop(name, None)
            self._started.pop(name, None)

    def finished(self, name: str) -> float | None:
        with self._lock:
            started = self._started.pop(name, None)
        if started is None:
            return None
        seconds = max(0.0, self.clock() - started)
        self.metrics.observe("si_reconcile_e2e_seconds", seconds, buckets=E2E_BUCKETS)
        return seconds
