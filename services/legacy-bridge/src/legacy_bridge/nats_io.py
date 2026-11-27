"""Synchronous facade over nats-py (own event loop thread): JetStream publish with PubAck wait, the KV state store, and the
core request-reply subscription for resync requests. NOT exercised against a real nats-server by the unit tests (the fake
in tests/fake_nats.py proves the publish wiring only): spike/gate steps in docs/design/cycle7-bridge-alarms.md section 8 cover the rest."""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Awaitable, Callable

from .envelopes import Message
from .log import log
from .state import RevisionConflict, State


class NatsIO:
    def __init__(self, url: str, name: str = "legacy-bridge", connect_timeout: float = 5.0, publish_timeout: float = 5.0) -> None:
        self.url, self.name, self.connect_timeout, self.publish_timeout = url, name, connect_timeout, publish_timeout
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="nats-loop", daemon=True)
        self.thread.start()
        self.nc: Any = None
        self.js: Any = None
        self.connected_once = False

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
            self.connected_once = True

    def connect(self) -> None:
        self._run(self._ensure(), self.connect_timeout + 2)

    # ------------------------------------------------------------------ publish
    async def _publish(self, messages: list[Message]) -> None:
        await self._ensure()
        # Async publish: every PubAck is awaited; the first error aborts the pass (nothing is advanced).
        await asyncio.gather(*(self.js.publish(m.subject, m.payload, headers={"Nats-Msg-Id": m.msg_id}, timeout=self.publish_timeout)
                               for m in messages))

    def publish(self, messages: list[Message]) -> None:
        self._run(self._publish(messages), self.publish_timeout + self.connect_timeout + 5)

    # ------------------------------------------------------------------ plain KV put (1.3.0 status mode: latest value per key, no CAS)
    def kv_put(self, bucket: str, key: str, value: bytes) -> None:
        async def _put() -> None:
            await self._ensure()
            kvs = self.__dict__.setdefault("_kvs", {})
            if bucket not in kvs:
                kvs[bucket] = await self.js.key_value(bucket)
            await kvs[bucket].put(key, value)
        self._run(_put(), self.publish_timeout + self.connect_timeout + 5)

    # ------------------------------------------------------------------ resync subscription (core request-reply)
    def subscribe(self, subject: str, handler: Callable[[bytes], bytes]) -> None:
        async def _sub() -> None:
            await self._ensure()

            async def cb(msg: Any) -> None:
                try:
                    reply = handler(msg.data)
                except Exception as exc:              # never let a bad request kill the subscription
                    log("resync.handler_error", level="error", error=str(exc)[:200])
                    reply = b'{"accepted":false,"error":"internal error"}'
                if msg.reply:
                    await msg.respond(reply)
            await self.nc.subscribe(subject, cb=cb)
        self._run(_sub(), self.connect_timeout + 2)

    def close(self) -> None:
        async def _close() -> None:
            if self.nc is not None and not self.nc.is_closed:
                await self.nc.drain()
        try:
            self._run(_close(), 5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


class KvState:
    """StateStore on a KV bucket created by the platform bootstrap (never created here)."""

    def __init__(self, io: NatsIO, bucket: str, key: str, state_cls: Any = State) -> None:
        self.io, self.bucket, self.key, self.state_cls = io, bucket, key, state_cls
        self.kv: Any = None

    async def _kv(self) -> Any:
        await self.io._ensure()
        if self.kv is None:
            self.kv = await self.io.js.key_value(self.bucket)
        return self.kv

    def load(self) -> tuple[State, int] | None:
        from nats.js.errors import KeyDeletedError, KeyNotFoundError

        async def _load() -> tuple[State, int] | None:
            kv = await self._kv()
            try:
                entry = await kv.get(self.key)
            except (KeyNotFoundError, KeyDeletedError):
                return None
            return self.state_cls.loads(entry.value), entry.revision
        return self.io._run(_load(), 10)

    def create(self, state: State) -> int:
        from nats.js.errors import KeyWrongLastSequenceError

        async def _create() -> int:
            kv = await self._kv()
            try:
                return await kv.create(self.key, state.dumps())
            except KeyWrongLastSequenceError as exc:
                raise RevisionConflict(str(exc)) from exc
        return self.io._run(_create(), 10)

    def update(self, state: State, revision: int) -> int:
        from nats.js.errors import KeyWrongLastSequenceError

        async def _update() -> int:
            kv = await self._kv()
            try:
                return await kv.update(self.key, state.dumps(), last=revision)
            except KeyWrongLastSequenceError as exc:
                raise RevisionConflict(str(exc)) from exc
        return self.io._run(_update(), 10)
