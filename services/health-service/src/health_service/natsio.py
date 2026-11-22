"""nats-py wiring (NOT exercised by the unit tests; they use fakes; needs a nats-server: gates G3/G5/G9/G10/G14):

* `KvWatcher`: JetStream KV watches on a private asyncio loop of every replica: NODE_STATE (all keys -> NodeCache), SOURCE_STATE (all keys -> SourceFeed)
  and SI_LEGACY_BRIDGE/status. Reconnects forever; every odd value is skipped (one bad value must never kill the watch, cycle 13 test F-2).
* `EventPublisher`: JetStream publish with `Nats-Msg-Id` from the leader's outbox, synchronous facade over its own loop."""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, Callable, Protocol

from .log import log
from .nodes import NodeCache
from .selection import SourceFeed


class Publisher(Protocol):
    def publish(self, subject: str, msg_id: str, data: bytes) -> None: ...
    def close(self) -> None: ...


class KvWatcher(threading.Thread):
    def __init__(self, url: str, nodes: NodeCache, feed: SourceFeed, node_bucket: str, state_bucket: str, bridge_bucket: str, bridge_key: str,
                 name: str = "health-service", detail_bucket: str = "SOURCE_DETAIL") -> None:
        super().__init__(name="kv-watch", daemon=True)
        self.url, self.nodes, self.feed, self.detail_bucket = url, nodes, feed, detail_bucket
        self.node_bucket, self.state_bucket, self.bridge_bucket, self.bridge_key, self.client_name = node_bucket, state_bucket, bridge_bucket, bridge_key, name
        self.halt = threading.Event()
        self.connected = False
        self.node_synced = False

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(self._main())
        finally:
            loop.close()

    def stop(self) -> None:
        self.halt.set()

    async def _main(self) -> None:
        import nats
        while not self.halt.is_set():
            nc = None
            try:
                nc = await nats.connect(self.url, name=self.client_name, max_reconnect_attempts=-1, reconnect_time_wait=1, connect_timeout=3,
                                        ping_interval=10, max_outstanding_pings=2)
                js = nc.jetstream()
                self.connected = True
                log("kv.connected")
                await asyncio.gather(self._watch_nodes(js, nc), self._watch_state(js, nc), self._watch_bridge(js, nc), self._watch_detail(js, nc))
            except Exception as exc:                               # noqa: BLE001
                log("kv.watch_failed", level="warning", error=type(exc).__name__)
            finally:
                self.connected = False
                self.node_synced = False
                if nc is not None:
                    try:
                        await nc.close()
                    except Exception:                              # noqa: BLE001
                        pass
            await asyncio.sleep(2.0)

    async def _updates(self, watcher: Any, nc: Any, handler: Callable[[Any], None], on_synced: Callable[[], None] | None = None) -> None:
        import nats.errors
        while not self.halt.is_set() and not nc.is_closed:
            try:
                entry = await watcher.updates(timeout=2.0)
            except (asyncio.TimeoutError, nats.errors.TimeoutError):
                continue
            if entry is None:                                      # end of the initial values
                if on_synced:
                    on_synced()
                continue
            try:
                handler(entry)
            except Exception as exc:                               # noqa: BLE001
                log("kv.bad_value", level="warning", error=type(exc).__name__)

    async def _watch_nodes(self, js: Any, nc: Any) -> None:
        kv = await js.key_value(self.node_bucket)
        watcher = await kv.watchall()

        def handle(entry: Any) -> None:
            self.nodes.on_entry(entry.key, None if entry.operation in ("DEL", "PURGE") or not entry.value else bytes(entry.value))

        def synced() -> None:
            self.node_synced = True
            self.nodes.synced = True
        log("kv.watching", bucket=self.node_bucket)
        await self._updates(watcher, nc, handle, synced)

    async def _watch_state(self, js: Any, nc: Any) -> None:
        kv = await js.key_value(self.state_bucket)
        watcher = await kv.watchall()

        def handle(entry: Any) -> None:
            if entry.operation in ("DEL", "PURGE") or not entry.value:
                self.feed.on_state(entry.key, None)
            else:
                self.feed.on_state(entry.key, json.loads(entry.value))

        def synced() -> None:
            self.feed.synced = True
        log("kv.watching", bucket=self.state_bucket)
        await self._updates(watcher, nc, handle, synced)

    async def _watch_detail(self, js: Any, nc: Any) -> None:
        """Containers C3: SOURCE_DETAIL is optional (created by the platform step; an empty name disables it). A missing bucket never stops
        the other watches: retried every 30 s, over-size states then keep `truncated` (the UI shows them without per-PID detail)."""
        if not self.detail_bucket:
            return
        while not self.halt.is_set() and not nc.is_closed:
            try:
                kv = await js.key_value(self.detail_bucket)
                watcher = await kv.watchall()
            except Exception as exc:                               # noqa: BLE001 - bucket not created yet
                log("kv.detail_unavailable", level="warning", bucket=self.detail_bucket, error=type(exc).__name__)
                await asyncio.sleep(30.0)
                continue

            def handle(entry: Any) -> None:
                self.feed.on_detail(entry.key, None if entry.operation in ("DEL", "PURGE") or not entry.value else json.loads(entry.value))
            log("kv.watching", bucket=self.detail_bucket)
            await self._updates(watcher, nc, handle)
            return

    async def _watch_bridge(self, js: Any, nc: Any) -> None:
        kv = await js.key_value(self.bridge_bucket)
        watcher = await kv.watch(self.bridge_key)

        def handle(entry: Any) -> None:
            self.feed.on_bridge(None if entry.operation in ("DEL", "PURGE") or not entry.value else json.loads(entry.value))
        await self._updates(watcher, nc, handle)


class EventPublisher:
    def __init__(self, url: str, name: str = "health-service", timeout: float = 5.0) -> None:
        self.url, self.client_name, self.timeout = url, name, timeout
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="nats-publish", daemon=True)
        self.thread.start()
        self.nc: Any = None
        self.js: Any = None

    def _run(self, coro: Any, timeout: float) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except Exception:
            fut.cancel()
            raise

    async def _ensure(self) -> None:
        if self.nc is None or self.nc.is_closed:
            import nats
            self.nc = await nats.connect(self.url, connect_timeout=3, allow_reconnect=True, max_reconnect_attempts=-1, name=self.client_name)
            self.js = self.nc.jetstream()

    async def _publish(self, subject: str, msg_id: str, data: bytes) -> None:
        await self._ensure()
        await self.js.publish(subject, data, headers={"Nats-Msg-Id": msg_id}, timeout=self.timeout)

    def publish(self, subject: str, msg_id: str, data: bytes) -> None:
        self._run(self._publish(subject, msg_id, data), self.timeout + 3)

    def close(self) -> None:
        try:
            if self.nc is not None:
                self._run(self.nc.close(), 3)
        except Exception:                                          # noqa: BLE001
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
