"""HTTP API (every replica): `/api/reports/*` exactly as the monolith's `ApiHandler._reports` (the HTTPRoute sends the legacy paths here),
the same resources under `/v1/reports/*`, and /healthz /readyz /metrics. The handler SUBCLASSES the baseline streamscope ApiHandler
(response framing: `_json`, `_send`, `_query`, `_request_json`), like the other services."""
from __future__ import annotations

import time
from http.server import ThreadingHTTPServer
from typing import Any, Callable

import psycopg
from streamscope.app import ApiHandler
from streamscope.reporting.api import ConflictError, NotFound

from .log import log
from .metrics import Metrics

SERVED_BY = "report-service"


class _Settings:
    settings = {"access_log": False}


def make_handler(svc: Any, store: Any, metrics: Metrics, health: Callable[[], list[str]], leader: Callable[[], dict[str, Any]]) -> type:
    class Handler(ApiHandler):
        server_version = "report-service"
        manager = _Settings()

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            super().end_headers()

        def _route(self, method: str) -> None:
            started, self._status = time.time(), 0
            path, query = self._query()
            try:
                if method == "GET" and path == "/healthz":
                    problems = health()
                    self._json({"status": "ok" if not problems else "stalled", "problems": problems}, 200 if not problems else 503)
                elif method == "GET" and path == "/readyz":
                    try:
                        store.ping()
                        self._json({"status": "ready"})
                    except psycopg.Error as exc:
                        self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
                elif method == "GET" and path == "/metrics":
                    self._send(metrics.render().encode(), "text/plain; version=0.0.4")
                elif method == "GET" and path == "/v1/reports/status":
                    self._json({"leader": leader(), "queue": svc.jobs.qsize(), "version": svc.cfg.version})
                elif path == "/api/reports" or path.startswith("/api/reports/") or path == "/v1/reports" or path.startswith("/v1/reports/"):
                    self._reports(method, path, query)
                else:
                    self._json({"error": "not found"}, 404)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:200])
                metrics.inc("db_errors_total")
                self._json({"error": "database unavailable"}, 503)
            if path not in ("/healthz", "/readyz", "/metrics"):
                metrics.inc("http_requests_total")
                metrics.observe("http_seconds", time.time() - started)
                log("http", method=method, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        def _reports(self, method: str, path: str, query: dict[str, str]) -> None:
            """`ApiHandler._reports` of the monolith (app.py), same guard, statuses and error texts."""
            try:
                body = None
                if method == "POST":
                    # JSON-only forces a CORS preflight, so other sites cannot create, run or send reports.
                    if self.headers.get_content_type() != "application/json":
                        self.close_connection = True
                        raise ValueError("send report requests as application/json")
                    body = self._request_json()
                    if not isinstance(body, dict):
                        raise ValueError("send a JSON object")
                status, kind, payload, headers = svc.handle(method, path, query, body)
                if kind == "json":
                    self._json(payload, status)
                else:
                    self._send(payload, kind, status, headers)
            except NotFound as exc:
                self._json({"error": str(exc)}, 404)
            except ConflictError as exc:
                self._json({"error": str(exc)}, 409)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                self._json({"error": str(exc)}, 400)

        def do_GET(self) -> None:
            self._route("GET")

        def do_HEAD(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_DELETE(self) -> None:
            self._route("DELETE")

    return Handler


def serve_http(port: int, handler: type) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), handler)
    httpd.daemon_threads = True
    return httpd
