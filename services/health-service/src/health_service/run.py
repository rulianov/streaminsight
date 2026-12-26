"""`run`: wire everything and block until a signal (kept apart from __main__ so the tests can build the pieces separately)."""
from __future__ import annotations

import threading
import time
from typing import Any

from streamscope.reporting.maintenance import Feed

from . import httpc
from .alarms import AlarmSource
from .api import Context, serve_http
from .config import Config
from .kubecache import KubeCache, KubePoller
from .log import log
from .maintenance import Cleaner
from .metrics import Metrics
from .natsio import EventPublisher, KvWatcher
from .nodes import NodeCache
from .report import DiskPoller, ProcessInfo
from .runtime import Runtime
from .selection import SourceFeed
from .shutdown import Shutdown
from .store import PgStore
from .tz import TimezoneProvider


class AnalysisStats:
    """`inputs.running_analyses` = ts-analysis `GET /v1/analyses/stats` `.running`, cached 10 s (the last value when it is unreachable)."""

    def __init__(self, base: str, ttl_s: float = 10.0) -> None:
        self.base, self.ttl_s = base, ttl_s
        self.at, self.value = 0.0, 0
        self._lock = threading.Lock()

    def __call__(self) -> int:
        now = time.time()
        with self._lock:
            if now - self.at < self.ttl_s:
                return self.value
            self.at = now
        try:
            running = int(httpc.get_json(self.base, "/v1/analyses/stats", 2.0)["running"])
            with self._lock:
                self.value = running
        except (httpc.Unavailable, KeyError, TypeError, ValueError):
            pass
        return self.value


def serve(cfg: Config, store: PgStore, kube: Any) -> int:
    metrics = Metrics()
    nodes, feed, kcache = NodeCache(), SourceFeed(feed_stale_s=cfg.feed_stale_s, probe_stale_s=cfg.probe_stale_s), KubeCache()
    tz = TimezoneProvider(cfg.notification_url, cfg.server_timezone)
    pvc = DiskPoller(cfg.disks)
    pvc.start()
    publisher = EventPublisher(cfg.nats_url) if cfg.nats_url else None
    poller = KubePoller(kube, kcache, cfg.app_namespaces, cfg.ingest_namespace, cfg.kube_poll_s)
    poller.start()
    watcher = None
    if cfg.nats_url:
        watcher = KvWatcher(cfg.nats_url, nodes, feed, cfg.kv_node_state, cfg.kv_source_state, cfg.kv_bridge, cfg.bridge_key,
                            detail_bucket=cfg.kv_source_detail)
        watcher.start()
    runtime = Runtime(cfg, store, kube, metrics, nodes, feed, kcache, publisher, tz, pvc)
    maintenance = Feed(cfg.reports_url)
    maintenance.start()
    ctx = Context(cfg, store, runtime, metrics, nodes, feed, kcache, AlarmSource(cfg.alarm_url), Cleaner(cfg, store), tz, pvc, ProcessInfo(),
                  AnalysisStats(cfg.analysis_url), planned=maintenance.planned)
    httpd = serve_http(cfg.http_port, ctx)
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    stop = threading.Event()
    shutdown = Shutdown(stop, runtime.drain)
    shutdown.install()                                             # after the NATS client and the poller threads have started ...
    runtime.start()
    shutdown.install()                                             # ... and again once everything is up: nothing started since can have replaced the handlers
    log("started", version=cfg.version, schema=cfg.db_schema, lease=cfg.lease_name, event_subject=cfg.initial_event_subject, nodes_namespace=cfg.namespace)
    while not stop.wait(1.0):
        runtime.supervise()
        if not shutdown.handlers_intact():
            log("signals.replaced", level="warning")
            shutdown.install()
    # D-5: the Lease is released and the outbox flushed by `shutdown` already (thread). The HTTP server stays up for a grace period with /readyz 503 and
    # `Connection: close` on every answer, so the endpoint controller / Gateway stop sending traffic BEFORE the listener closes; then the requests being handled finish.
    ctx.draining.set()
    log("http.draining", grace_s=cfg.http_grace_s)
    time.sleep(cfg.http_grace_s)
    shutdown.done.wait(cfg.drain_s + 15)
    httpd.shutdown()
    httpd.server_close()
    if not ctx.wait_idle(cfg.http_inflight_s):
        log("http.inflight_timeout", level="warning")
    poller.stop()
    pvc.halt.set()
    if watcher is not None:
        watcher.stop()
    if publisher is not None:
        publisher.close()
    store.close()
    return 0
