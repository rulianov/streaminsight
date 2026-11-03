"""/healthz /readyz /status /metrics on 8080 (tester and kubelet only; there is no route)."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

HEALTH_WINDOW_S = 30.0


def make_handler(bridge: Any, metrics: Any, clock: Any = time.time) -> type[BaseHTTPRequestHandler]:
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
            now = clock()
            if path == "/healthz":      # the loop made progress (even a failed pass) recently
                ok = bridge.last_pass_at and now - bridge.last_pass_at < HEALTH_WINDOW_S or (now - bridge.started_at < HEALTH_WINDOW_S)
                self._json({"status": "ok" if ok else "stalled"}, 200 if ok else 503)
            elif path == "/readyz":     # informational: the last pass succeeded recently
                ok = bridge.last_ok_at and now - bridge.last_ok_at < HEALTH_WINDOW_S
                self._json({"status": "ready" if ok else "not ready", "last_error": bridge.last_error}, 200 if ok else 503)
            elif path == "/status":
                self._json(bridge.status())
            elif path == "/metrics":
                self._send(metrics.render().encode(), "text/plain; version=0.0.4")
            else:
                self._json({"error": "not found"}, 404)

        do_HEAD = do_GET

    return Handler


def serve(bridge: Any, metrics: Any, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), make_handler(bridge, metrics))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    return httpd
