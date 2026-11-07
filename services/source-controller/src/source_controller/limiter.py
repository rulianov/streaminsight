"""Token bucket with an injectable clock (design 6). `try_acquire` never blocks; `wait_time` tells a caller when to come back."""
from __future__ import annotations

import threading
import time
from typing import Callable


class TokenBucket:
    def __init__(self, rate: float, burst: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.rate, self.burst, self.clock = float(rate), float(burst), clock
        self._tokens = float(burst)
        self._at = clock()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = self.clock()
        self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
        self._at = now

    def try_acquire(self, n: float = 1.0) -> bool:
        with self._lock:
            self._refill()
            if self._tokens >= n:
                self._tokens -= n
                return True
            return False

    def wait_time(self, n: float = 1.0) -> float:
        with self._lock:
            self._refill()
            return 0.0 if self._tokens >= n else (n - self._tokens) / self.rate if self.rate > 0 else float("inf")


class EventLimiter:
    """At most one Event per (CR, reason) per `per_key_s`, and `rate` per second in total (design 6)."""

    def __init__(self, per_key_s: float, rate: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_key_s, self.clock = per_key_s, clock
        self.total = TokenBucket(rate, max(rate, 1.0), clock)
        self._last: dict[tuple[str, str], float] = {}

    def allow(self, cr: str, reason: str) -> bool:
        now = self.clock()
        last = self._last.get((cr, reason))
        if last is not None and now - last < self.per_key_s:
            return False
        if not self.total.try_acquire():
            return False
        self._last[(cr, reason)] = now
        if len(self._last) > 20000:                           # bound the memory: forget the oldest half
            for key in sorted(self._last, key=self._last.get)[:10000]:   # type: ignore[arg-type]
                del self._last[key]
        return True
