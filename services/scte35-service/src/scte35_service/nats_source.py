"""nats-py wiring for the ingest: an ordered JetStream consumer started from a stream sequence, a stream-info probe and the core
request used by anti-entropy. Synchronous facade over a private event-loop thread (as the outbox publisher in ts-analysis).
NOT exercised against a real nats-server by the unit tests: the deployer's gate A (design 8.3, 8.6, 8.7) covers it."""
from __future__ import annotations

import asyncio
import queue
import threading
import time
from typing import Any, Awaitable

from .ingest import Delivered, StreamInfo
from .log import log


class NatsSource:
    def __init__(self, url: str, stream: str, subject_filter: str, name: str = "scte35-service", connect_timeout: float = 5.0) -> None:
        self.url, self.stream, self.filter, self.name, self.connect_timeout = url, stream, subject_filter, name, connect_timeout
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="nats-loop", daemon=True)
        self.thread.start()
        self.nc: Any = None
        self.js: Any = None
        self.sub: Any = None
        self.q: queue.Queue[Delivered] = queue.Queue()
        self.pending_cache = 0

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
            self.nc = await nats.connect(self.url, connect_timeout=self.connect_timeout, allow_reconnect=True,
                                         max_reconnect_attempts=-1, name=self.name)
            self.js = self.nc.jetstream()

    # ------------------------------------------------------------------ Source protocol
    def stream_info(self) -> StreamInfo:
        async def _info() -> StreamInfo:
            await self._ensure()
            state = (await self.js.stream_info(self.stream, subjects_filter=self.filter)).state
            return StreamInfo(state.first_seq, state.last_seq, state.messages, sum((state.subjects or {}).values()))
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
            self.sub = await self.js.subscribe(self.filter, cb=cb, stream=self.stream, ordered_consumer=True, config=config,
                                               pending_msgs_limit=100_000)
        self._run(_start(), self.connect_timeout + 10)

    def stop(self) -> None:
        sub, self.sub = self.sub, None
        if sub is not None:
            async def _stop() -> None:
                try:
                    await sub.unsubscribe()
                except Exception:
                    pass
            try:
                self._run(_stop(), 5)
            except Exception:
                pass

    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]:
        out: list[Delivered] = []
        deadline = time.monotonic() + wait_s
        try:
            out.append(self.q.get(timeout=max(wait_s, 0.001)))          # block for the first message only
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
        """Messages not yet applied: the consumer's num_pending (server side) plus what sits in the local queue."""
        sub = self.sub
        server = 0
        if sub is not None:
            async def _info() -> int:
                return (await sub.consumer_info()).num_pending or 0
            try:
                server = self._run(_info(), 5)
            except Exception as exc:
                log("ingest.consumer_info_failed", level="warning", error=str(exc)[:200])
        self.pending_cache = server + self.q.qsize()
        return self.pending_cache

    def request(self, subject: str, payload: bytes, timeout: float) -> bytes:
        async def _req() -> bytes:
            await self._ensure()
            return (await self.nc.request(subject, payload, timeout=timeout)).data
        return self._run(_req(), timeout + self.connect_timeout + 2)

    def publish(self, subject: str, data: bytes, msg_id: str, timeout: float = 5.0) -> None:
        """A JetStream publish with its acknowledgement (ad marker alarms)."""
        async def _publish() -> None:
            await self._ensure()
            await self.js.publish(subject, data, timeout=timeout, headers={"Nats-Msg-Id": msg_id})
        self._run(_publish(), timeout + self.connect_timeout + 2)

    def close(self) -> None:
        self.stop()

        async def _close() -> None:
            if self.nc is not None and not self.nc.is_closed:
                await self.nc.drain()
        try:
            self._run(_close(), 5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
