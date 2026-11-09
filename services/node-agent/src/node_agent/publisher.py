"""JetStream KV publisher on a private asyncio loop. Keeps ONLY the newest unsent value per key (no backlog: a counter sample carries the deltas, an
older one is worthless), reconnects forever with back-off. NOT exercised by the unit tests (needs a nats-server): gate G3/G12."""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Protocol

from .log import log


class Publisher(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def last_ok_at(self) -> float: ...
    def close(self) -> None: ...


class NatsKvPublisher(threading.Thread):
    def __init__(self, url: str, bucket: str, name: str = "node-agent", clock: Any = time.time) -> None:
        super().__init__(name="kv-publisher", daemon=True)
        self.url, self.bucket, self.client_name, self.clock = url, bucket, name, clock
        self._latest: dict[str, bytes] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.ok_at = 0.0
        self.failures = 0
        self.puts = 0
        self.started_at = clock()

    def put(self, key: str, data: bytes) -> None:
        with self._lock:
            self._latest[key] = data
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            loop.call_soon_threadsafe(wake.set)

    def last_ok_at(self) -> float:
        return self.ok_at

    def close(self) -> None:
        self._stop.set()
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            loop.call_soon_threadsafe(wake.set)

    def run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        finally:
            self._loop.close()

    async def _main(self) -> None:
        import nats
        self._wake = asyncio.Event()
        delay = 1.0
        while not self._stop.is_set():
            nc = None
            try:
                nc = await nats.connect(self.url, name=self.client_name, max_reconnect_attempts=-1, reconnect_time_wait=1, connect_timeout=3,
                                        ping_interval=10, max_outstanding_pings=2)
                kv = await nc.jetstream().key_value(self.bucket)
                log("kv.connected", bucket=self.bucket)
                delay = 1.0
                while not self._stop.is_set() and not nc.is_closed:
                    with self._lock:
                        batch, self._latest = self._latest, {}
                    for key, data in batch.items():
                        try:
                            await asyncio.wait_for(kv.put(key, data), 3.0)
                            self.ok_at, self.puts = self.clock(), self.puts + 1
                        except Exception:                          # noqa: BLE001  (keep it for the next round unless a newer value arrived)
                            self.failures += 1
                            with self._lock:
                                self._latest.setdefault(key, data)
                            raise
                    self._wake.clear()
                    try:
                        await asyncio.wait_for(self._wake.wait(), 1.0)
                    except asyncio.TimeoutError:
                        pass
            except Exception as exc:                               # noqa: BLE001
                self.failures += 1
                log("kv.put_failed", level="warning", error=type(exc).__name__)
            finally:
                if nc is not None:
                    try:
                        await nc.close()
                    except Exception:                              # noqa: BLE001
                        pass
            if not self._stop.is_set():
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10.0)
