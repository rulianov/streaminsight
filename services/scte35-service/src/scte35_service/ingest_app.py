"""`python -m scte35_service ingest`: the ingest loop plus a tiny HTTP server (/healthz /readyz /metrics). No outbox: the only events this
service publishes are the ad marker alarms (watch.py)."""
from __future__ import annotations

import json
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import watch
from .config import Config
from .ingest import Ingest
from .log import log
from .metrics import Metrics

HEALTH_WINDOW_S = 30.0


def make_handler(ingest: Ingest, store: Any, clock: Any = time.time) -> type[BaseHTTPRequestHandler]:
    import psycopg

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj: Any, status: int = 200) -> None:
            self._send(json.dumps(obj, separators=(",", ":")).encode(), "application/json", status)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/healthz":          # the loop made progress (even an idle batch) recently
                ok = clock() - ingest.last_progress < HEALTH_WINDOW_S
                self._json({"status": "ok" if ok else "stalled"}, 200 if ok else 503)
            elif path == "/readyz":         # the database answers and the subscription is up
                try:
                    store.ping()
                    ok = ingest.subscribed
                except psycopg.Error:
                    ok = False
                self._json({"status": "ready" if ok else "not ready"}, 200 if ok else 503)
            elif path == "/metrics":
                self._send(ingest.metrics.render().encode(), "text/plain; version=0.0.4")
            else:
                self._json({"error": "not found"}, 404)

        do_HEAD = do_GET

    return Handler


def run_ingest(cfg: Config, store: Any) -> int:
    from .nats_source import NatsSource
    metrics = Metrics("scte35_")
    source = NatsSource(cfg.nats_url, cfg.stream, cfg.subject_filter)
    ingest = Ingest(cfg, store, source, metrics)
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(ingest, store))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    stop = threading.Event()

    def on_signal(_signum: int, _frame: Any) -> None:
        log("ingest.stopping")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log("ingest.starting", stream=cfg.stream, filter=cfg.subject_filter, anti_entropy_s=cfg.anti_entropy_s, start=cfg.ingest_start)
    publisher = None
    if cfg.health_url and cfg.registry_url:             # 2.7.0: ad marker supervision, on its own connection and thread
        publisher = NatsSource(cfg.nats_url, cfg.stream, cfg.subject_filter, name="scte35-service-watch")
        watcher = watch.PgWatch(store, publisher.publish, cfg.version)
        threading.Thread(target=watch.run, args=(watcher, cfg, stop), name="watch", daemon=True).start()
    ingest.run_forever(stop)
    httpd.shutdown()
    if publisher is not None:
        publisher.close()
    source.close()
    return 0
