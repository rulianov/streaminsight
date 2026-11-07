"""NATS side of the operator (design 7: subscribe to the two KV buckets, publish `set_active` only), on the operator's asyncio loop.

* `watch(bucket, handler)`: KV watch with reconnect; `handler(bucket_is_shadow, cr_name, value | None)` is called on the loop thread.
* `NatsMessenger.set_active`: called from reconcile worker threads; request-reply to `si.v1.probe.ctl.<pod_uid>.set_active` (probe-worker 1.1.0).
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from .log import log

KV_SHADOW = "SOURCE_STATE_SHADOW"
KV_PRIMARY = "SOURCE_STATE"


def ctl_subject(pod_uid: str) -> str:
    return f"si.v1.probe.ctl.{pod_uid}.set_active"


class NatsHub:
    def __init__(self, url: str) -> None:
        self.url, self.nc, self.js = url, None, None
        self.connected = asyncio.Event()

    async def connect(self, stop: asyncio.Event) -> None:
        import nats
        delay = 1.0
        while not stop.is_set():
            try:
                self.nc = await nats.connect(self.url, name="source-controller", max_reconnect_attempts=-1, reconnect_time_wait=1,
                                             connect_timeout=3, ping_interval=10, max_outstanding_pings=2)
                self.js = self.nc.jetstream()
                self.connected.set()
                log("nats.connected")
                return
            except Exception as exc:                            # noqa: BLE001
                log("nats.connect_failed", level="warning", error=type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)

    async def watch(self, bucket: str, handler: Callable[[bool, str, dict[str, Any] | None], None], stop: asyncio.Event) -> None:
        import nats.errors
        shadow = bucket == KV_SHADOW
        while not stop.is_set():
            try:
                await self.connected.wait()
                kv = await self.js.key_value(bucket)
                watcher = await kv.watchall()
                log("kv.watching", bucket=bucket)
                while not stop.is_set():
                    try:
                        entry = await watcher.updates(timeout=2.0)
                    except (asyncio.TimeoutError, nats.errors.TimeoutError):
                        continue
                    if entry is None:                           # end of the initial values
                        continue
                    if entry.operation in ("DEL", "PURGE") or not entry.value:
                        handler(shadow, entry.key, None)
                        continue
                    try:                                        # one odd value must never kill the watch (cycle 13 test F-2: TypeError every 2 s)
                        handler(shadow, entry.key, json.loads(entry.value))
                    except Exception as exc:                    # noqa: BLE001
                        log("kv.bad_value", level="warning", bucket=bucket, error=type(exc).__name__)
            except Exception as exc:                            # noqa: BLE001
                log("kv.watch_failed", level="warning", bucket=bucket, error=type(exc).__name__)
                await asyncio.sleep(2.0)

    async def _request(self, subject: str, payload: bytes) -> bool:
        import nats.errors
        try:
            reply = await self.nc.request(subject, payload, timeout=2.0)
        except (nats.errors.NoRespondersError, nats.errors.TimeoutError, asyncio.TimeoutError):
            return False
        try:
            return bool(json.loads(reply.data).get("ok"))
        except ValueError:
            return False

    def messenger(self, loop: asyncio.AbstractEventLoop) -> "NatsMessenger":
        return NatsMessenger(self, loop)


class NatsMessenger:
    def __init__(self, hub: NatsHub, loop: asyncio.AbstractEventLoop) -> None:
        self.hub, self.loop = hub, loop

    def set_active(self, pod_uid: str, active: bool, epoch: int) -> bool:
        if self.hub.nc is None:
            return False
        payload = json.dumps({"v": 1, "args": {"active": active, "epoch": epoch}}, separators=(",", ":")).encode()
        try:
            return asyncio.run_coroutine_threadsafe(self.hub._request(ctl_subject(pod_uid), payload), self.loop).result(6.0)
        except Exception as exc:                                # noqa: BLE001
            log("set_active.failed", level="warning", error=type(exc).__name__)
            return False
