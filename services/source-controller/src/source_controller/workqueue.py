"""One level-triggered work queue keyed by CR name (design 0, 3).

* `add(key)` is idempotent: a key is queued at most once. Adding a key that is in flight marks it dirty, so it is queued again when the
  worker calls `done` (at most one worker per key, no lost wake-up).
* `add_after(key, delay)` schedules a later wake-up; the earliest one per key wins.
* The core is synchronous with an injected clock (unit tests); `run_worker` is the asyncio shell around it.
"""
from __future__ import annotations

import asyncio
import heapq
import random
import time
from typing import Awaitable, Callable


class WorkQueue:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._ready: list[str] = []
        self._queued: set[str] = set()
        self._processing: set[str] = set()
        self._dirty: set[str] = set()
        self._timers: list[tuple[float, int, str]] = []
        self._due: dict[str, float] = {}
        self._seq = 0
        self.wake = asyncio.Event() if _has_loop() else None

    def _poke(self) -> None:
        if self.wake is not None:
            try:
                self.wake.set()
            except RuntimeError:
                pass

    def depth(self) -> int:
        return len(self._queued) + len(self._due)

    def add(self, key: str) -> None:
        if key in self._processing:
            self._dirty.add(key)
            return
        if key not in self._queued:
            self._queued.add(key)
            self._ready.append(key)
            self._poke()

    def add_after(self, key: str, delay: float) -> None:
        if delay <= 0:
            self.add(key)
            return
        when = self.clock() + delay
        if key in self._due and self._due[key] <= when:
            return
        self._due[key] = when
        self._seq += 1
        heapq.heappush(self._timers, (when, self._seq, key))
        self._poke()

    def _promote(self) -> None:
        now = self.clock()
        while self._timers and self._timers[0][0] <= now:
            when, _, key = heapq.heappop(self._timers)
            if self._due.get(key) == when:
                del self._due[key]
                self.add(key)

    def pop(self) -> str | None:
        """Next key to work on, or None. The caller MUST call `done(key)`."""
        self._promote()
        while self._ready:
            key = self._ready.pop(0)
            self._queued.discard(key)
            if key in self._processing:
                self._dirty.add(key)
                continue
            self._processing.add(key)
            return key
        return None

    def done(self, key: str) -> None:
        self._processing.discard(key)
        if key in self._dirty:
            self._dirty.discard(key)
            self.add(key)

    def next_due_in(self) -> float | None:
        self._promote()
        if self._ready:
            return 0.0
        return max(0.0, self._timers[0][0] - self.clock()) if self._timers else None

    def forget(self, key: str) -> None:
        self._due.pop(key, None)


def _has_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


async def run_worker(queue: WorkQueue, handler: Callable[[str], Awaitable[float | None]], stop: asyncio.Event,
                     on_error: Callable[[str, Exception], None] | None = None) -> None:
    """Pull keys until `stop`. `handler` returns None or a delay after which the key is looked at again (rate-limit back-off, settle waits)."""
    if queue.wake is None:
        queue.wake = asyncio.Event()
    while not stop.is_set():
        key = queue.pop()
        if key is None:
            queue.wake.clear()
            delay = queue.next_due_in()
            try:
                await asyncio.wait_for(queue.wake.wait(), timeout=min(delay, 1.0) if delay is not None else 1.0)
            except asyncio.TimeoutError:
                pass
            continue
        try:
            again = await handler(key)
            if again is not None:
                queue.add_after(key, again)
        except Exception as exc:                              # noqa: BLE001  (one bad CR must not stop the worker)
            if on_error:
                on_error(key, exc)
            queue.add_after(key, 5.0 + random.random() * 5.0)
        finally:
            queue.done(key)
