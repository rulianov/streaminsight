"""`python -m alarm_service ingest`: the ingest loop plus a tiny HTTP server (/healthz /readyz /metrics) and the outbox publisher."""
from __future__ import annotations

import json
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import Any

from streamscope import incident_api

from .channels import Channels
from .config import Config
from .httpserver import make_server
from .ingest import Ingest
from .log import log
from .metrics import Metrics

HEALTH_WINDOW_S = 30.0


def start_incident_writer(cfg: Config, store: Any, metrics: Metrics, stop: threading.Event,
                          every: float = incident_api.EVERY_S) -> threading.Thread:
    """2.7.0: this pod opens and closes the incidents. Its trouble never stops the ingest."""
    def failed(exc: Exception) -> None:
        metrics.inc("incident_look_failures_total")
        log("incidents.look_failed", level="warning", error=f"{type(exc).__name__}: {str(exc)[:200]}")

    thread = threading.Thread(target=incident_api.write, name="incidents", daemon=True,
                              args=(store, Channels(cfg).read, stop, failed, every))
    thread.start()
    return thread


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
                    store.ready()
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
    from .outbox import NatsPublisher, OutboxPublisher
    metrics = Metrics("alarms_")
    source = NatsSource(cfg.nats_url, cfg.stream, cfg.subject_filter)
    ingest = Ingest(cfg, store, source, metrics)
    httpd = make_server(("0.0.0.0", cfg.http_port), make_handler(ingest, store), cfg.http_backlog)
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    publisher = NatsPublisher(cfg.nats_url)
    outbox = OutboxPublisher(store, publisher)
    outbox.start()
    stop = threading.Event()

    def on_signal(_signum: int, _frame: Any) -> None:
        log("ingest.stopping")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log("ingest.starting", stream=cfg.stream, filter=cfg.subject_filter, anti_entropy_s=cfg.anti_entropy_s,
        publish_recorded=cfg.publish_recorded)
    writer = start_incident_writer(cfg, store, metrics, stop)
    ingest.run_forever(stop)
    writer.join(timeout=10)
    httpd.shutdown()
    outbox.halt.set()
    publisher.close()
    source.close()
    return 0
