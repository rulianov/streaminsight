"""nats-py wiring for the two ordered consumers (alarm.recorded, health.event): same facade as alarm-service's (own event-loop thread, a queue, a
start sequence). NOT exercised against a real nats-server by the unit tests: gates G6/G9."""
from __future__ import annotations

import asyncio
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Protocol

from .log import log


@dataclass(frozen=True)
class Delivered:
    subject: str
    seq: int
    data: bytes


@dataclass(frozen=True)
class StreamInfo:
    first_seq: int
    last_seq: int


class Source(Protocol):
    def stream_info(self) -> StreamInfo: ...
    def start(self, from_seq: int) -> None: ...
    def stop(self) -> None: ...
    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]: ...
    def pending(self) -> int: ...
    @property
    def connected(self) -> bool: ...


class NatsSource:
    def __init__(self, url: str, stream: str, subject_filter: str, name: str, connect_timeout: float = 5.0) -> None:
        self.url, self.stream, self.filter, self.name, self.connect_timeout = url, stream, subject_filter, name, connect_timeout
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name=f"nats-{name}", daemon=True)
        self.thread.start()
        self.nc: Any = None
        self.js: Any = None
        self.sub: Any = None
        self.q: queue.Queue[Delivered] = queue.Queue()

    def _run(self, coro: Awaitable[Any], timeout: float) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)     # type: ignore[arg-type]
        try:
            return fut.result(timeout)
        except Exception:
            fut.cancel()
            raise

    async def _ensure(self) -> None:
        if self.nc is None or self.nc.is_closed:
            import nats
            self.nc = await nats.connect(self.url, connect_timeout=self.connect_timeout, allow_reconnect=True, max_reconnect_attempts=-1, name=self.name)
            self.js = self.nc.jetstream()

    @property
    def connected(self) -> bool:
        nc = self.nc
        return bool(nc is not None and nc.is_connected)

    def stream_info(self) -> StreamInfo:
        async def _info() -> StreamInfo:
            await self._ensure()
            state = (await self.js.stream_info(self.stream)).state
            return StreamInfo(state.first_seq, state.last_seq)
        return self._run(_info(), self.connect_timeout + 5)

    def start(self, from_seq: int) -> None:
        self.stop()
        self.q = queue.Queue()
        q = self.q

        async def _start() -> None:
            from nats.js.api import ConsumerConfig, DeliverPolicy
            await self._ensure()

            async def cb(msg: Any) -> None:
                q.put(Delivered(msg.subject, msg.metadata.sequence.stream, msg.data))
            config = ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_SEQUENCE, opt_start_seq=max(1, from_seq))
            self.sub = await self.js.subscribe(self.filter, cb=cb, stream=self.stream, ordered_consumer=True, config=config, pending_msgs_limit=100_000)
        self._run(_start(), self.connect_timeout + 10)

    def stop(self) -> None:
        sub, self.sub = self.sub, None
        if sub is not None:
            async def _stop() -> None:
                try:
                    await sub.unsubscribe()
                except Exception:                                  # noqa: BLE001
                    pass
            try:
                self._run(_stop(), 5)
            except Exception:                                      # noqa: BLE001
                pass

    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]:
        out: list[Delivered] = []
        deadline = time.monotonic() + wait_s
        try:
            out.append(self.q.get(timeout=max(wait_s, 0.001)))
        except queue.Empty:
            return out
        while len(out) < max_n:
            remaining = deadline - time.monotonic()
            try:
                out.append(self.q.get_nowait() if remaining <= 0 else self.q.get(timeout=remaining))
            except queue.Empty:
                break
        return out

    def pending(self) -> int:
        sub = self.sub
        server = 0
        if sub is not None:
            async def _info() -> int:
                return (await sub.consumer_info()).num_pending or 0
            try:
                server = self._run(_info(), 5)
            except Exception as exc:                               # noqa: BLE001
                log("ingest.consumer_info_failed", level="warning", error=str(exc)[:200])
        return server + self.q.qsize()

    def close(self) -> None:
        self.stop()

        async def _close() -> None:
            if self.nc is not None and not self.nc.is_closed:
                await self.nc.drain()
        try:
            self._run(_close(), 5)
        except Exception:                                          # noqa: BLE001
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
