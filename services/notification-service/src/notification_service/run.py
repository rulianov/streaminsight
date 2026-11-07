"""`run`: wire everything and block until a signal (kept apart from __main__ so the tests can build the pieces separately)."""
from __future__ import annotations

import threading
import time
from typing import Any

from .api import Context, serve_http
from .config import Config
from .feeds import Feeds
from .log import log
from .metrics import Metrics
from .nats_source import NatsSource
from .runtime import Runtime
from .service import SettingsService
from .shutdown import Shutdown
from .store import PgStore


def serve(cfg: Config, store: PgStore, kube: Any, webhooks: Any) -> int:
    metrics = Metrics()
    feeds = Feeds(cfg.feed_stale_s, cfg.probe_stale_s)
    sources: dict[str, Any] = {}
    if cfg.nats_url:
        sources = {"alarm": NatsSource(cfg.nats_url, cfg.stream, cfg.alarm_subject, "notification-service-alarm"),
                   "health": NatsSource(cfg.nats_url, cfg.stream, cfg.health_subject, "notification-service-health")}
    runtime = Runtime(cfg, store, kube, metrics, feeds, sources, webhooks)
    svc = SettingsService(cfg, store, webhooks)
    httpd = serve_http(cfg.http_port, Context(svc, store, metrics, runtime.problems))
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    stop = threading.Event()
    shutdown = Shutdown(stop, runtime.drain)
    shutdown.install()
    runtime.start()
    shutdown.install()                                             # again, after everything is up: nothing started since can have replaced the handlers
    if cfg.timezone not in ("UTC", "Etc/UTC", "GMT", "Etc/GMT") and time.tzname[0] in ("UTC", "GMT"):
        log("timezone.unknown", level="warning", timezone=cfg.timezone, hint="no tzdata for this zone in the image? times in messages fall back to UTC (design Q5)")
    log("started", version=cfg.version, timezone=cfg.timezone, schema=cfg.db_schema, lease=cfg.lease_name, instance=cfg.default_instance,
        test_mode=cfg.test_mode, indoubt=cfg.indoubt_policy, retry=cfg.retry, max_alarm_age_s=cfg.max_alarm_age_s, localtime=time.strftime("%Z"))
    while not stop.wait(1.0):
        runtime.supervise()
        if not shutdown.handlers_intact():
            log("signals.replaced", level="warning")
            shutdown.install()
    shutdown.done.wait(cfg.drain_s + 15)
    httpd.shutdown()
    for src in sources.values():
        try:
            src.close()
        except Exception:                                          # noqa: BLE001
            pass
    store.close()
    return 0
