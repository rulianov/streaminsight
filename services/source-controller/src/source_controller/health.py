"""Liveness model (cycle 13 test F-7). The old single heartbeat was refreshed only when a reconcile ran, so an idle leader went "stalled" after 90 s.
Health is now a set of independent checks, each of which is TRUE-stuck detection, not "was there any work":

  loop      an independent ticker task on the event loop ticks every few seconds            -> the loop itself is alive
  lease     the last successful Lease renewal (leader) / standby tick is recent             -> leader renewal is not stuck
  workers   no reconcile has been in flight longer than `max_reconcile_s`                   -> no worker thread is wedged in an API call
  tasks     the long-running tasks (kopf operator, KV watches, workers, renewal) are alive  -> a crashed watch/informer is noticed
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable


class Health:
    def __init__(self, clock: Callable[[], float] = time.time, loop_max_s: float = 30.0, lease_max_s: float = 60.0, max_reconcile_s: float = 180.0) -> None:
        self.clock, self.loop_max_s, self.lease_max_s, self.max_reconcile_s = clock, loop_max_s, lease_max_s, max_reconcile_s
        self._lock = threading.Lock()
        self._ticks: dict[str, float] = {"loop": clock(), "lease": clock()}
        self._inflight: dict[str, float] = {}
        self._tasks: dict[str, Any] = {}

    def tick(self, name: str) -> None:
        with self._lock:
            self._ticks[name] = self.clock()

    def begin(self, key: str) -> None:
        with self._lock:
            self._inflight[key] = self.clock()

    def end(self, key: str) -> None:
        with self._lock:
            self._inflight.pop(key, None)

    def watch_task(self, name: str, task: Any) -> None:
        self._tasks[name] = task

    def problems(self) -> list[str]:
        now = self.clock()
        with self._lock:
            out = []
            if now - self._ticks["loop"] > self.loop_max_s:
                out.append(f"event loop silent for {int(now - self._ticks['loop'])} s")
            if now - self._ticks["lease"] > self.lease_max_s:
                out.append(f"lease renewal silent for {int(now - self._ticks['lease'])} s")
            stuck = [k for k, t in self._inflight.items() if now - t > self.max_reconcile_s]
            if stuck:
                out.append(f"{len(stuck)} reconcile(s) stuck over {int(self.max_reconcile_s)} s")
        for name, task in self._tasks.items():
            if task.done():
                out.append(f"task {name} has ended")
        return out
