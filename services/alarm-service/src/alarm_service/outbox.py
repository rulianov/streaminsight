"""Outbox publisher: a thread in each API pod drains table `outbox` into JetStream.

Every 2 s, in one transaction: SELECT ... FOR UPDATE SKIP LOCKED (so replicas never publish the same row twice at once),
js.publish with header Nats-Msg-Id, delete acked rows, commit. On error: back off up to 30 s. NATS being down never affects
the UI: rows just accumulate. A missing stream makes publish fail ("no responders") and rows wait.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any

from .log import log


class NatsPublisher:
    """Synchronous facade over nats-py (own event loop thread). Connects lazily, reconnects by itself."""

    def __init__(self, url: str, connect_timeout: float = 2.0) -> None:
        self.url, self.connect_timeout = url, connect_timeout
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="nats-loop", daemon=True)
        self.thread.start()
        self.nc: Any = None
        self.js: Any = None

    async def _publish(self, subject: str, payload: bytes, msg_id: str, timeout: float) -> None:
        if self.nc is None or self.nc.is_closed:
            import nats
            self.nc = await nats.connect(self.url, connect_timeout=self.connect_timeout, allow_reconnect=True,
                                         max_reconnect_attempts=-1, name="alarm-service")
            self.js = self.nc.jetstream()
        await self.js.publish(subject, payload, headers={"Nats-Msg-Id": msg_id}, timeout=timeout)

    def publish(self, subject: str, msg_id: str, payload: str, timeout: float = 5.0) -> None:
        fut = asyncio.run_coroutine_threadsafe(self._publish(subject, payload.encode(), msg_id, timeout), self.loop)
        try:
            fut.result(timeout + self.connect_timeout + 2)
        except Exception:
            fut.cancel()
            raise

    def close(self) -> None:
        async def _close() -> None:
            if self.nc is not None and not self.nc.is_closed:
                await self.nc.close()
        try:
            asyncio.run_coroutine_threadsafe(_close(), self.loop).result(3)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


class OutboxPublisher(threading.Thread):
    def __init__(self, store: Any, publisher: Any, interval: float = 2.0, batch: int = 100, max_backoff: float = 30.0) -> None:
        super().__init__(name="outbox", daemon=True)
        self.store, self.publisher, self.interval, self.batch, self.max_backoff = store, publisher, interval, batch, max_backoff
        self.halt = threading.Event()
        self.backoff = 0.0

    def once(self) -> tuple[int, Exception | None]:
        sent, error = self.store.outbox_run(self.publisher.publish, self.batch)
        if error is not None:
            self.backoff = min(self.max_backoff, max(self.interval, self.backoff * 2))
            log("outbox.publish_failed", level="warning", sent=sent, error=str(error)[:200], backoff_s=self.backoff)
        else:
            self.backoff = 0.0
            if sent:
                log("outbox.published", count=sent)
        return sent, error

    def run(self) -> None:
        while not self.halt.wait(self.backoff or self.interval):
            try:
                self.once()
            except Exception as exc:        # database trouble: retry later
                self.backoff = min(self.max_backoff, max(self.interval, self.backoff * 2))
                log("outbox.error", level="error", error=str(exc).strip()[:300])
