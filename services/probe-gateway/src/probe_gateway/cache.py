"""Single-flight plus a short TTL cache for thumbnails of engine=probe sources (design 5.2, "Thumbnail load at scale").

Concurrent requests for the same key share one NATS request; a successful answer is reused for `ttl` seconds (the thumbnail interval of
legacy is 1 s). Failures are shared with the callers that were waiting but never cached.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class SingleFlight:
    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self.clock = ttl, clock
        self._lock = threading.Lock()
        self._flights: dict[str, _Flight] = {}
        self._cache: dict[str, tuple[float, Any]] = {}
        self.calls = 0                 # how many times `fn` really ran (tests, metrics)

    def do(self, key: str, fn: Callable[[], Any]) -> Any:
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and self.clock() - hit[0] < self.ttl:
                return hit[1]
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = self._flights[key] = _Flight()
        if not leader:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value
        try:
            self.calls += 1
            flight.value = fn()
            with self._lock:
                self._cache[key] = (self.clock(), flight.value)
        except BaseException as exc:            # noqa: BLE001  (shared with the waiters, then re-raised)
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._flights.pop(key, None)
            flight.done.set()
        return flight.value

    def forget(self, key: str) -> None:
        with self._lock:
            self._cache.pop(key, None)

    def prune(self) -> None:
        now = self.clock()
        with self._lock:
            for key in [k for k, (at, _) in self._cache.items() if now - at >= self.ttl]:
                del self._cache[key]
