"""The sampling loop: every NA_INTERVAL_S collect and publish two KV values; never block on NATS; never exit on a read error.

Shutdown (design 3.5): SIGTERM -> stop, publish nothing more, exit within 2 s. There is no Lease and no state to hand over. The handler is installed
after the NATS client has started and re-checked every iteration (cycle 13 lesson: a library may replace it)."""
from __future__ import annotations

import json
import signal
import threading
import time
from typing import Any, Callable

from .collect import Collector
from .config import Config, node_key
from .log import log
from .metrics import Metrics
from .publisher import Publisher


def encode(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":"), allow_nan=False).encode()


class Agent:
    def __init__(self, cfg: Config, collector: Collector, publisher: Publisher, metrics: Metrics, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.collector, self.publisher, self.metrics, self.clock = cfg, collector, publisher, metrics, clock
        self.stop = threading.Event()
        self.key = node_key(cfg.node_name)
        self.seq = int(clock() * 1000)             # monotonic across restarts: health-service ignores a sample whose seq did not advance
        self.started_at = clock()
        self.last_sample_at = 0.0
        self._handler: Any = None

    def step(self) -> None:
        started = self.clock()
        self.seq += 1
        try:
            doc = self.collector.sample(self.seq)
            pods = self.collector.pods_sample(self.seq)
            self.publisher.put(self.key, encode(doc))
            self.publisher.put(f"{self.key}.pods", encode(pods))
            self.last_sample_at = self.clock()
            self.metrics.inc("node_agent_samples_total")
            self.metrics.set("node_agent_sample_errors", len(doc.get("errors") or []))
            self.metrics.set("node_agent_pods", len(pods["pods"]))
            self.metrics.set("node_agent_pods_truncated", pods["truncated"])
        except Exception as exc:                                   # noqa: BLE001  (e.g. a NaN: encode refuses; the next sample is tried at once)
            self.metrics.inc("node_agent_sample_failures_total")
            log("sample.failed", level="error", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        self.metrics.observe("node_agent_sample_seconds", self.clock() - started)

    def healthy(self) -> bool:
        """A sample was published within `stale_s` (NATS stuck or sampling stuck -> False). Fresh process: grace of `stale_s`."""
        now = self.clock()
        if now - self.started_at < self.cfg.stale_s:
            return True
        return now - max(self.publisher.last_ok_at(), 0.0) <= self.cfg.stale_s and now - self.last_sample_at <= self.cfg.stale_s

    # ------------------------------------------------------------------ signals
    def _on_signal(self, signum: int, _frame: Any) -> None:
        log("signal.received", reason=signal.Signals(signum).name)
        self.stop.set()

    def install(self) -> bool:
        replaced = False
        if self._handler is None:
            self._handler = self._on_signal
        for sig in (signal.SIGTERM, signal.SIGINT):
            current = signal.getsignal(sig)
            if current is not self._handler and current not in (signal.SIG_DFL, signal.default_int_handler, None):
                replaced = True
            signal.signal(sig, self._handler)
        return replaced

    def handlers_intact(self) -> bool:
        return all(signal.getsignal(sig) is self._handler for sig in (signal.SIGTERM, signal.SIGINT))

    def run(self) -> int:
        self.install()
        log("started", node=self.cfg.node_name, interval_s=self.cfg.interval_s, bucket=self.cfg.bucket, key=self.key)
        while not self.stop.is_set():
            self.step()
            if not self.handlers_intact():
                log("signals.replaced", level="warning")
                self.install()
            self.stop.wait(self.cfg.interval_s)
        self.publisher.close()
        log("stopped")
        return 0
