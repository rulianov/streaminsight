"""Input-state feed (design 4): builds the list the monolith's `self.streams()` returned, from LiveSource CRs plus KV `SOURCE_STATE`.

Per source the feed follows the CR's `streaminsight.io/record` annotation:
* `record=probe` (with `engine=probe`): the probe's entry (`engine_hint=probe`, `active`, not `shadow`); a missing or stale one (older than
  NT_PROBE_STALE_S by `published_at`) becomes `status: restarting`, legacy's state for a configured input without a worker;
* anything else: legacy is the record. The entry written by legacy-bridge-status (`engine_hint=legacy`, `polled_at`); while that feed is stale
  (`SI_LEGACY_BRIDGE/status` older than NT_FEED_STALE_S, or ok=false, or the entry itself is old) the source is `frozen`: the engine takes no
  decision and keeps its state (the monolith skips the watch when `streams()` fails; a dead legacy-core notifies nothing either).

`streams()` raises `FeedUnavailable` before the first CR list and the first KV sync, and while the NATS watch is down for longer than the grace:
the engine then skips the whole watch (no false down/restored decision from silence).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Callable

from streamscope import channel_settings, service_info

from .log import log

A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
A_SETTINGS = "streaminsight.io/settings"          # channel settings (2.3.0); only `expected` is read here, never the contacts


class FeedUnavailable(Exception):
    pass


class Feeds:
    def __init__(self, state_stale_s: float = 10.0, probe_stale_s: float = 10.0, clock: Callable[[], float] = time.time,
                 cr_max_age_s: float = 60.0, kv_down_grace_s: float = 10.0) -> None:
        self.feed_stale_s, self.probe_stale_s, self.clock = state_stale_s, probe_stale_s, clock
        self.cr_max_age_s, self.kv_down_grace_s = cr_max_age_s, kv_down_grace_s
        self._lock = threading.RLock()
        self.crs: dict[str, dict[str, Any]] = {}
        self.crs_at = 0.0
        self.state: dict[str, dict[str, Any]] = {}          # CR name -> latest SOURCE_STATE value
        self.bridge: dict[str, Any] | None = None
        self.bridge_at = 0.0
        self.kv_synced = False
        self.kv_down_since: float | None = None
        self.last_streams: dict[str, Any] = {}

    # ------------------------------------------------------------------ writers (CR poller, KV watcher)
    def set_crs(self, crs: list[dict[str, Any]]) -> None:
        with self._lock:
            self.crs = {c["metadata"]["name"]: c for c in crs}
            self.crs_at = self.clock()

    def on_state(self, key: str, value: dict[str, Any] | None) -> None:
        with self._lock:
            if value is None:
                self.state.pop(key, None)
            elif isinstance(value, dict):
                self.state[key] = value

    def on_bridge(self, value: dict[str, Any] | None) -> None:
        with self._lock:
            self.bridge, self.bridge_at = (value if isinstance(value, dict) else None), self.clock()

    def set_kv(self, synced: bool, connected: bool) -> None:
        with self._lock:
            self.kv_synced = synced
            if connected:
                self.kv_down_since = None
            elif self.kv_down_since is None:
                self.kv_down_since = self.clock()

    # ------------------------------------------------------------------ reader
    def legacy_age(self) -> float | None:
        with self._lock:
            return None if self.bridge is None else max(0.0, self.clock() - float(self.bridge.get("polled_at") or 0.0))

    def legacy_fresh(self) -> bool:
        with self._lock:
            b = self.bridge
            return bool(b) and bool(b.get("ok")) and self.clock() - float(b.get("polled_at") or 0.0) <= self.feed_stale_s

    def streams(self) -> list[dict[str, Any]]:
        now = self.clock()
        with self._lock:
            if not self.crs_at or now - self.crs_at > self.cr_max_age_s:
                raise FeedUnavailable("LiveSource list is not available")
            if not self.kv_synced or (self.kv_down_since is not None and now - self.kv_down_since > self.kv_down_grace_s):
                raise FeedUnavailable("SOURCE_STATE watch is not available")
            legacy_ok = self.legacy_fresh()
            out: list[dict[str, Any]] = []
            probes = frozen = 0
            for name in sorted(self.crs):
                cr = self.crs[name]
                spec = cr.get("spec") or {}
                sid = spec.get("sourceId")
                if not isinstance(sid, str) or not sid:
                    continue
                ann = (cr.get("metadata") or {}).get("annotations") or {}
                enabled = spec.get("enabled", True) is not False
                label = spec.get("name") or sid
                entry = self.state.get(name)
                if ann.get(A_RECORD) == "probe" and ann.get(A_ENGINE) == "probe":
                    probes += 1
                    if entry and entry.get("engine_hint") == "probe" and entry.get("active") and not entry.get("shadow") \
                            and now - float(entry.get("published_at") or 0.0) <= self.probe_stale_s:
                        item = {**entry, "id": sid, "name": entry.get("name") or label, "enabled": enabled and entry.get("enabled", True),
                                "snapshot_at": float(entry["published_at"])}
                        # as health-service: what differs from the saved expected content becomes the "content changed" message
                        service_info.attach(item, channel_settings.decode(ann.get(A_SETTINGS))[1].get("expected"))
                        out.append(item)
                    else:
                        last = entry.get("last_packet_at") if entry and entry.get("engine_hint") == "probe" else None
                        out.append({"id": sid, "name": label, "enabled": enabled, "status": "restarting", "last_packet_at": last, "snapshot_at": now})
                    continue
                polled = float((entry or {}).get("polled_at") or 0.0)
                if not legacy_ok or not entry or entry.get("engine_hint") != "legacy" or now - polled > self.feed_stale_s:
                    frozen += 1
                    out.append({"id": sid, "name": label, "enabled": enabled, "frozen": True})
                    continue
                out.append({**entry, "id": sid, "name": entry.get("name") or label, "enabled": enabled and entry.get("enabled", True), "snapshot_at": polled})
            self.last_streams = {"sources": len(out), "probe_sources": probes, "frozen": frozen}
            return out


class KvWatcher(threading.Thread):
    """JetStream KV watches on a private asyncio loop: SOURCE_STATE (all keys) and SI_LEGACY_BRIDGE/status. Reconnects forever; every odd value is
    skipped (cycle 13 test F-2: one bad value must never kill the watch). NOT exercised by the unit tests (needs a nats-server): gate G4/G5."""

    def __init__(self, url: str, feeds: Feeds, state_bucket: str, bridge_bucket: str, bridge_key: str, name: str = "notification-service") -> None:
        super().__init__(name="kv-watch", daemon=True)
        self.url, self.feeds, self.state_bucket, self.bridge_bucket, self.bridge_key, self.client_name = url, feeds, state_bucket, bridge_bucket, bridge_key, name
        self.stop_event = threading.Event()
        self.connected = False
        self.loop: asyncio.AbstractEventLoop | None = None

    def run(self) -> None:
        self.loop = asyncio.new_event_loop()
        try:
            self.loop.run_until_complete(self._main())
        finally:
            self.loop.close()

    def stop(self) -> None:
        self.stop_event.set()

    async def _main(self) -> None:
        import nats
        while not self.stop_event.is_set():
            nc = None
            try:
                nc = await nats.connect(self.url, name=self.client_name, max_reconnect_attempts=-1, reconnect_time_wait=1, connect_timeout=3,
                                        ping_interval=10, max_outstanding_pings=2)
                js = nc.jetstream()
                self.connected = True
                self.feeds.set_kv(self.feeds.kv_synced, True)
                log("kv.connected")
                await asyncio.gather(self._watch_state(js, nc), self._watch_bridge(js, nc))
            except Exception as exc:                               # noqa: BLE001
                log("kv.watch_failed", level="warning", error=type(exc).__name__)
            finally:
                self.connected = False
                self.feeds.set_kv(False, False)
                if nc is not None:
                    try:
                        await nc.close()
                    except Exception:                              # noqa: BLE001
                        pass
            await asyncio.sleep(2.0)

    async def _updates(self, watcher: Any, nc: Any, handler: Callable[[Any], None], on_synced: Callable[[], None] | None = None) -> None:
        import nats.errors
        while not self.stop_event.is_set() and not nc.is_closed:
            try:
                entry = await watcher.updates(timeout=2.0)
            except (asyncio.TimeoutError, nats.errors.TimeoutError):
                self.feeds.set_kv(self.feeds.kv_synced, nc.is_connected)
                continue
            if entry is None:                                      # end of the initial values
                if on_synced:
                    on_synced()
                continue
            self.feeds.set_kv(self.feeds.kv_synced, True)
            try:
                handler(entry)
            except Exception as exc:                               # noqa: BLE001
                log("kv.bad_value", level="warning", error=type(exc).__name__)

    async def _watch_state(self, js: Any, nc: Any) -> None:
        kv = await js.key_value(self.state_bucket)
        watcher = await kv.watchall()

        def handle(entry: Any) -> None:
            if entry.operation in ("DEL", "PURGE") or not entry.value:
                self.feeds.on_state(entry.key, None)
            else:
                self.feeds.on_state(entry.key, json.loads(entry.value))
        log("kv.watching", bucket=self.state_bucket)
        await self._updates(watcher, nc, handle, lambda: self.feeds.set_kv(True, True))

    async def _watch_bridge(self, js: Any, nc: Any) -> None:
        kv = await js.key_value(self.bridge_bucket)
        watcher = await kv.watch(self.bridge_key)

        def handle(entry: Any) -> None:
            self.feeds.on_bridge(None if entry.operation in ("DEL", "PURGE") or not entry.value else json.loads(entry.value))
        await self._updates(watcher, nc, handle)


class CrPoller(threading.Thread):
    """Lists the LiveSources of the ingest namespace every `interval` seconds (read-only Role: get/list/watch). A list is simpler than an informer
    and as cheap at the design's size (5,000 CRs, about 2 KB each, every 5 s); the Role keeps `watch` for a later informer."""

    def __init__(self, kube: Any, namespace: str, feeds: Feeds, interval: float = 5.0) -> None:
        super().__init__(name="cr-poll", daemon=True)
        self.kube, self.namespace, self.feeds, self.interval = kube, namespace, feeds, interval
        self.stop_event = threading.Event()

    def once(self) -> None:
        self.feeds.set_crs(self.kube.list_livesources(self.namespace))

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.once()
            except Exception as exc:                               # noqa: BLE001
                log("cr.list_failed", level="warning", error=type(exc).__name__)
            self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()
