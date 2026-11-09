"""/healthz and /metrics on the host port NA_HTTP_PORT (hostNetwork: a node port; read-only, no secrets)."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from .metrics import Metrics


def serve_http(port: int, healthy: Callable[[], bool], metrics: Metrics, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "node-agent"

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                ok = healthy()
                self._send(json.dumps({"status": "ok" if ok else "stalled"}).encode(), "application/json", 200 if ok else 503)
            elif path == "/metrics":
                self._send(metrics.render().encode(), "text/plain; version=0.0.4")
            else:
                self._send(b'{"error":"not found"}', "application/json", 404)

        do_HEAD = do_GET

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd
