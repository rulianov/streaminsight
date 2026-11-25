"""nats-py on a private asyncio loop thread: the only place the probe talks to NATS (design 3.3, 4).

* Publisher: callers (the legacy supervisor thread) enqueue and return at once. Bounded queues drop the OLDEST entry (samples/pid 120,
  alarms/SCTE-35 10,000); the drain task publishes with `js.publish` (ack wait 5 s, at most 64 in flight) and retries a failed or
  unacknowledged message with the SAME `Nats-Msg-Id` until it is older than 90 s, then drops and counts it. Reception never depends on NATS.
* State: a single latest-value slot written to the KV stream subject `$KV.<bucket>.<key>` (what `kv.put` publishes), replaced by newer values.
* Commands: a plain core subscription whose handler runs on a thread pool (ProcessWorker._call blocks); replies are published from the loop.
* Connection: `max_reconnect_attempts=-1`, `reconnect_time_wait=1`, `ping_interval=10`, `max_outstanding_pings=2` (a blackholed connection is
  stale in about 30 s; nats-py defaults to 120 s); the first connect is retried by `Bus._main`
  (nats-py raises when the server is unreachable at start), so the pod starts receiving before NATS is reachable.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .log import log

QUEUE_FAST = 120          # samples and pid rates
QUEUE_EVENTS = 10_000     # alarms and SCTE-35
IN_FLIGHT = 64
ACK_TIMEOUT_S = 5.0
RETRY_UNTIL_S = 90.0
CONNECT_OPTIONS: dict[str, Any] = {"connect_timeout": 2, "max_reconnect_attempts": -1, "reconnect_time_wait": 1,
                                   "ping_interval": 10, "max_outstanding_pings": 2}


@dataclass
class Item:
    kind: str                     # "fast" | "event" | "state"
    subject: str
    payload: bytes
    headers: dict[str, str] = field(default_factory=dict)
    enqueued: float = field(default_factory=time.monotonic)
    attempts: int = 0


@dataclass
class CommandReply:
    data: bytes
    headers: dict[str, str] | None = None


# handler(subject, payload, headers) -> CommandReply | None ; runs on the command pool
CommandHandler = Callable[[str, bytes, dict[str, str]], "CommandReply | None"]


class Bus:
    def __init__(self, url: str, name: str = "probe-worker", *, queue_fast: int = QUEUE_FAST, queue_events: int = QUEUE_EVENTS,
                 retry_until_s: float = RETRY_UNTIL_S, ack_timeout_s: float = ACK_TIMEOUT_S, in_flight: int = IN_FLIGHT,
                 command_threads: int = 4, connect: Callable[[], Any] | None = None, options: dict[str, Any] | None = None) -> None:
        self.url, self.name = url, name
        self.options = {**CONNECT_OPTIONS, **(options or {})}
        self._connect_fn = connect                         # tests: replaces nats.connect
        self.queue_fast, self.queue_events = queue_fast, queue_events
        self.retry_until_s, self.ack_timeout_s, self.in_flight = retry_until_s, ack_timeout_s, in_flight
        self._lock = threading.Lock()
        self._fast: deque[Item] = deque()
        self._events: deque[Item] = deque()
        self._state: Item | None = None
        self._detail: Item | None = None       # cycle 23 C3: PID detail of an over-size state (latest value only)
        self.drops = 0                                     # queue overflow + aged out
        self.published = 0
        self.publish_errors = 0
        self.tick = time.monotonic()                       # updated by the loop every second: the watchdog's "NATS loop alive" signal
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="bus", daemon=True)
        self._pool = ThreadPoolExecutor(max_workers=command_threads, thread_name_prefix="cmd")
        self._nc: Any = None
        self._js: Any = None
        self._wake: asyncio.Event | None = None
        self._closing = False
        self._sub: Any = None
        self._command_handler: CommandHandler | None = None
        self._ctl_sub: Any = None                          # 1.1.0: control subject of this pod (set_active), subscribed whether active or not
        self._ctl_handler: CommandHandler | None = None
        self._group_subs: dict[str, Any] = {}              # 1.4.0: group id -> core subscription `si.v1.capture.group.<gid>.*`
        self._group_handler: CommandHandler | None = None
        self._tasks: list[asyncio.Task] = []
        self._inflight_now = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._main(), self.loop)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    async def _main(self) -> None:
        self._wake = asyncio.Event()
        self._tasks.append(asyncio.ensure_future(self._ticker()))
        self._tasks.append(asyncio.ensure_future(self._drain()))
        while self._nc is None and not self._closing:
            try:
                if self._connect_fn is not None:
                    self._nc = await self._connect_fn()
                else:
                    import nats
                    self._nc = await nats.connect(self.url, name=self.name, error_cb=self._on_error, disconnected_cb=self._on_disconnected,
                                                  reconnected_cb=self._on_reconnected, closed_cb=self._on_closed, **self.options)
                self._js = self._nc.jetstream()
            except Exception as exc:                        # noqa: BLE001  (bad auth, DNS ...: retry; reception does not depend on this)
                log("bus.connect_failed", level="warning", error=type(exc).__name__)
                self._nc = None
                await asyncio.sleep(2.0)
        self._poke()

    async def _ticker(self) -> None:
        while not self._closing:
            self.tick = time.monotonic()
            await asyncio.sleep(1.0)

    async def _on_error(self, exc: Exception) -> None:
        log("bus.error", level="warning", error=type(exc).__name__)

    async def _on_disconnected(self) -> None:
        log("bus.disconnected", level="warning")

    async def _on_reconnected(self) -> None:
        log("bus.reconnected")
        self._poke()

    async def _on_closed(self) -> None:
        log("bus.closed", level="warning")

    @property
    def connected(self) -> bool:
        return self._nc is not None and bool(getattr(self._nc, "is_connected", False))

    @property
    def max_payload(self) -> int:
        return int(getattr(self._nc, "max_payload", 1048576) or 1048576)

    def wait_connected(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.connected:
                return True
            time.sleep(0.05)
        return self.connected

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"queued_fast": len(self._fast), "queued_events": len(self._events), "drops": self.drops, "published": self.published,
                    "publish_errors": self.publish_errors}

    # ------------------------------------------------------------------ enqueue (any thread, never blocks)
    def publish_nowait(self, kind: str, subject: str, payload: bytes, headers: dict[str, str] | None = None) -> None:
        item = Item(kind, subject, payload, dict(headers or {}))
        with self._lock:
            queue, cap = (self._fast, self.queue_fast) if kind == "fast" else (self._events, self.queue_events)
            queue.append(item)
            while len(queue) > cap:
                queue.popleft()
                self.drops += 1
        self._poke()

    def put_state(self, bucket: str, key: str, payload: bytes) -> None:
        with self._lock:
            self._state = Item("state", f"$KV.{bucket}.{key}", payload)
        self._poke()

    def put_detail(self, bucket: str, key: str, payload: bytes) -> None:
        """Latest-value KV write like put_state, in its own slot (sent right after the state, never retried)."""
        with self._lock:
            self._detail = Item("state", f"$KV.{bucket}.{key}", payload)
        self._poke()

    def _poke(self) -> None:
        if self._wake is not None and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:
                pass

    def pending(self) -> int:
        with self._lock:
            return len(self._fast) + len(self._events) + (1 if self._state else 0) + (1 if self._detail else 0) + self._inflight_now

    # ------------------------------------------------------------------ drain
    def _next(self) -> Item | None:
        with self._lock:
            if self._events:
                return self._events.popleft()
            if self._state is not None:
                item, self._state = self._state, None
                return item
            if self._detail is not None:
                item, self._detail = self._detail, None
                return item
            if self._fast:
                return self._fast.popleft()
        return None

    def _requeue(self, item: Item) -> None:
        with self._lock:
            queue, cap = (self._fast, self.queue_fast) if item.kind == "fast" else (self._events, self.queue_events)
            if len(queue) >= cap:
                self.drops += 1                            # the retried message is the oldest of all
                return
            queue.appendleft(item)

    async def _drain(self) -> None:
        assert self._wake is not None
        sem = asyncio.Semaphore(self.in_flight)
        while True:
            if self._js is None or not self.connected:
                self._wake.clear()
                if self._closing:
                    return
                try:
                    await asyncio.wait_for(self._wake.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass
                continue
            item = self._next()
            if item is None:
                self._wake.clear()
                if self._closing:
                    return
                if self._next_peek():
                    continue
                try:
                    await asyncio.wait_for(self._wake.wait(), 1.0)
                except asyncio.TimeoutError:
                    pass
                continue
            await sem.acquire()
            self._inflight_now += 1
            asyncio.ensure_future(self._send(item, sem))

    def _next_peek(self) -> bool:
        with self._lock:
            return bool(self._events or self._fast or self._state or self._detail)

    async def _send(self, item: Item, sem: asyncio.Semaphore) -> None:
        try:
            headers = item.headers or None
            await self._js.publish(item.subject, item.payload, timeout=self.ack_timeout_s, headers=headers)
            self.published += 1
        except Exception as exc:                            # noqa: BLE001  (timeout, no stream, connection loss)
            self.publish_errors += 1
            if item.kind != "state":
                if time.monotonic() - item.enqueued < self.retry_until_s:
                    item.attempts += 1
                    self._requeue(item)
                    await asyncio.sleep(min(0.2 * item.attempts, 2.0))
                else:
                    with self._lock:
                        self.drops += 1
                    log("publish.dropped", level="warning", subject=item.subject.rsplit(".", 1)[0], error=type(exc).__name__)
        finally:
            self._inflight_now -= 1
            sem.release()
            self._poke()

    # ------------------------------------------------------------------ KV read, request, commands
    def kv_get(self, bucket: str, key: str, timeout_s: float = 3.0) -> bytes | None:
        """Last value of a KV key (the stream's last message on `$KV.<bucket>.<key>`), None if absent or unreachable."""
        async def get() -> bytes | None:
            from nats.js.errors import NotFoundError
            try:
                msg = await self._js.get_last_msg(f"KV_{bucket}", f"$KV.{bucket}.{key}")
            except NotFoundError:
                return None
            return bytes(msg.data) if msg.data else None
        try:
            return asyncio.run_coroutine_threadsafe(asyncio.wait_for(get(), timeout_s), self.loop).result(timeout_s + 1)
        except Exception as exc:                            # noqa: BLE001
            log("kv.read_failed", level="warning", error=type(exc).__name__)
            return None

    def has_responder(self, subject: str, payload: bytes, timeout_s: float = 1.0) -> bool:
        """True if somebody answers a request on `subject` (duplicate-responder safety net)."""
        async def ask() -> bool:
            import nats.errors as errors
            try:
                await self._nc.request(subject, payload, timeout=timeout_s)
                return True
            except (errors.NoRespondersError, errors.TimeoutError, asyncio.TimeoutError):
                return False
        try:
            return asyncio.run_coroutine_threadsafe(ask(), self.loop).result(timeout_s + 2)
        except Exception:                                   # noqa: BLE001
            return False

    def subscribe_commands(self, pattern: str, handler: CommandHandler) -> None:
        self._command_handler = handler
        if self._sub is not None:                           # 1.1.0: set_active(true) twice must not leave two subscriptions
            return

        async def sub() -> None:
            self._sub = await self._nc.subscribe(pattern, cb=self._on_command)
        asyncio.run_coroutine_threadsafe(sub(), self.loop).result(5)

    def unsubscribe_commands(self) -> None:
        if self._sub is None:
            return

        async def unsub() -> None:
            try:
                await self._sub.unsubscribe()
            except Exception:                               # noqa: BLE001
                pass
        asyncio.run_coroutine_threadsafe(unsub(), self.loop).result(5)
        self._sub = None

    def subscribe_control(self, subject: str, handler: CommandHandler) -> None:
        """1.1.0: a second plain subscription (the pod-addressed control subject) that survives `unsubscribe_commands`."""
        self._ctl_handler = handler

        async def sub() -> None:
            self._ctl_sub = await self._nc.subscribe(subject, cb=self._on_control)
        asyncio.run_coroutine_threadsafe(sub(), self.loop).result(5)

    # ------------------------------------------------------------------ cycle 30: capture group subjects (core NATS only)
    def subscribe_group(self, gid: str, handler: CommandHandler) -> None:
        """Plain subscription `si.v1.capture.group.<gid>.*` (stop, disarm, fired, ended, alive). Idempotent. Raises when not connected.
        The handler's reply (if any) is sent only for a request (message with a reply subject)."""
        self._group_handler = handler
        if gid in self._group_subs:
            return

        async def sub() -> None:
            self._group_subs[gid] = await self._nc.subscribe(f"si.v1.capture.group.{gid}.*", cb=self._on_group)
        asyncio.run_coroutine_threadsafe(sub(), self.loop).result(5)

    def unsubscribe_group(self, gid: str) -> None:
        subscription = self._group_subs.pop(gid, None)
        if subscription is None:
            return

        async def unsub() -> None:
            try:
                await subscription.unsubscribe()
            except Exception:                               # noqa: BLE001
                pass
        try:
            asyncio.run_coroutine_threadsafe(unsub(), self.loop).result(5)
        except Exception:                                   # noqa: BLE001
            pass

    def publish_core(self, subject: str, payload: bytes) -> bool:
        """Fire-and-forget core publish from any thread (never blocks, never queues: group messages are only useful now; the 20 s
        heartbeat timeout covers a lost one). False when the connection is down."""
        if not self.connected or self.loop.is_closed():
            return False

        async def pub() -> None:
            try:
                await self._nc.publish(subject, payload)
            except Exception as exc:                        # noqa: BLE001
                log("group.publish_failed", level="warning", error=type(exc).__name__)
        try:
            asyncio.run_coroutine_threadsafe(pub(), self.loop)
        except RuntimeError:
            return False
        return True

    async def _on_group(self, msg: Any) -> None:
        self.loop.run_in_executor(self._pool, self._handle_group, msg, self._group_handler)

    def _handle_group(self, msg: Any, handler: CommandHandler | None) -> None:
        if handler is None:
            return
        try:
            reply = handler(msg.subject, bytes(msg.data), dict(msg.headers or {}))
        except Exception as exc:                            # noqa: BLE001
            log("group.crash", level="error", error=type(exc).__name__)
            reply = CommandReply(b'{"ok":false,"status":500,"error":"internal error"}') if msg.reply else None
        if reply is None or not msg.reply:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._nc.publish(msg.reply, reply.data, headers=reply.headers or None), self.loop).result(5)
        except Exception as exc:                            # noqa: BLE001
            log("group.reply_failed", level="warning", error=type(exc).__name__)

    async def _on_command(self, msg: Any) -> None:
        self.loop.run_in_executor(self._pool, self._handle, msg, self._command_handler)

    async def _on_control(self, msg: Any) -> None:
        self.loop.run_in_executor(self._pool, self._handle, msg, self._ctl_handler)

    def _handle(self, msg: Any, handler: CommandHandler | None) -> None:
        if handler is None or not msg.reply:
            return
        try:
            reply = handler(msg.subject, bytes(msg.data), dict(msg.headers or {}))
        except Exception as exc:                            # noqa: BLE001  (the handler maps its own errors; this is the last resort)
            log("cmd.crash", level="error", error=type(exc).__name__)
            reply = CommandReply(b'{"ok":false,"status":500,"error":"internal error"}')
        if reply is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._nc.publish(msg.reply, reply.data, headers=reply.headers or None), self.loop).result(5)
        except Exception as exc:                            # noqa: BLE001
            log("cmd.reply_failed", level="warning", error=type(exc).__name__)

    # ------------------------------------------------------------------ shutdown
    def stop(self, drain_s: float = 20.0) -> None:
        """Flush the queues for at most `drain_s`, then `drain()` the connection and stop the loop."""
        deadline = time.monotonic() + drain_s
        while self.connected and self.pending() and time.monotonic() < deadline:
            time.sleep(0.05)
        self._closing = True
        self._poke()

        async def close() -> None:
            try:
                if self._nc is not None and getattr(self._nc, "is_connected", False):
                    await asyncio.wait_for(self._nc.drain(), 5)
                elif self._nc is not None:
                    await self._nc.close()
            except Exception:                               # noqa: BLE001
                pass
            for task in self._tasks:
                task.cancel()
            await asyncio.sleep(0)
        try:
            asyncio.run_coroutine_threadsafe(close(), self.loop).result(8)
        except Exception:                                   # noqa: BLE001
            pass
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.loop.call_soon_threadsafe(self.loop.stop)
