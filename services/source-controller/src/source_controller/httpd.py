"""/healthz, /readyz, /metrics on a daemon thread (design 9). Both replicas are Ready (the standby is healthy); `si_leader` says who works.

With `tests` (2.3.0) also the input tests probe-gateway passes on: POST /v1/input-tests and GET /v1/input-tests/{id}, on any replica."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .metrics import Metrics

TESTS_PATH = "/v1/input-tests"
MAX_BODY = 8 * 1024


def serve(port: int, metrics: Metrics, problems: Callable[[], list[str]], tests: Any = None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/healthz", "/readyz"):
                found = problems()
                self._send(200 if not found else 503, json.dumps({"status": "ok" if not found else "stalled", "problems": found}).encode())
            elif path == "/metrics":
                self._send(200, metrics.render().encode(), "text/plain; version=0.0.4")
            elif tests is not None and path.startswith(TESTS_PATH + "/"):
                status, body = tests.get(path[len(TESTS_PATH) + 1:])
                self._send(status, json.dumps(body).encode())
            else:
                self._send(404, b'{"error":"not found"}')

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length", "0")
            if tests is None or self.path != TESTS_PATH or not length.isdigit() or int(length) > MAX_BODY:
                self.close_connection = True
                self._send(404, b'{"error":"not found"}')
                return
            raw = self.rfile.read(int(length))
            if self.headers.get_content_type() != "application/json":
                status, body = 400, {"error": "send the input as application/json"}
            else:
                try:
                    status, body = tests.start(json.loads(raw))
                except ValueError:
                    status, body = 400, {"error": "the request is not JSON"}
            self._send(status, json.dumps(body).encode())

    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    return httpd
