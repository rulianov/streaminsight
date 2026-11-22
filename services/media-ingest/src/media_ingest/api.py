"""HTTP API of media-ingest: /api/ingest/*, /api/upload-servers*, /api/inbox* (same paths, bodies and error texts as the
monolith: the route functions are the monolith's own, borrowed unbound from streamscope.app.ApiHandler), plus
/internal/inbox/received (FTP pod -> watcher), /healthz and /readyz."""
from __future__ import annotations

import hmac
import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from streamscope.app import INGEST_PREFIXES, ApiHandler

from .log import log


class MediaRoots:
    """`library.resolve` for POST /api/ingest/checksum: a regular file below the media root, not in .staging."""

    def __init__(self, root: str) -> None:
        self.root = Path(root).resolve()

    def resolve(self, value: Any) -> tuple[Path, None]:
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError("path is required")
        path = Path(value).resolve()
        if not path.is_relative_to(self.root) or any(p.startswith(".") for p in path.relative_to(self.root).parts):
            raise ValueError("path is outside the media library")
        if not path.is_file():
            raise ValueError("file does not exist")
        return path, None


class App:
    def __init__(self, cfg: Any, store: Any, ingest: Any, servers: Any, inbox: Any) -> None:
        self.cfg, self.store, self.ingest, self.servers, self.inbox = cfg, store, ingest, servers, inbox
        self.library = MediaRoots(cfg.media_root)


def make_handler(app: App) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        ingest = app.ingest
        upload_servers = app.servers
        inbox = app.inbox
        library = app.library
        _ingest_api = ApiHandler._ingest_api
        _ingest_route = ApiHandler._ingest_route
        _servers_route = ApiHandler._servers_route
        _request_json = ApiHandler._request_json
        _query = ApiHandler._query

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, separators=(",", ":"), default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _refresh(self) -> None:
            app.ingest.refresh()
            app.servers.desired = app.servers._load()

        def _route(self, method: str) -> None:
            path, query = self._query()
            try:
                if path == "/healthz":
                    return self._json({"ok": True})
                if path == "/readyz":
                    app.store.ping()
                    return self._json({"ok": True})
                if path == "/internal/inbox/received" and method == "POST":
                    token = self.headers.get("X-SI-Token", "")
                    data = self._request_json()
                    if app.cfg.ftp_received_token and not hmac.compare_digest(token, app.cfg.ftp_received_token):
                        return self._json({"error": "forbidden"}, 403)
                    inbox_path = Path(app.cfg.pq_dir) / "inbox"
                    relative = str(data.get("relative") or "").lstrip("/")
                    app.inbox.ftp_received(str(inbox_path / relative), str(data.get("account") or ""),
                                           str(data.get("client") or ""))
                    return self._json({"ok": True}, 202)
                if path.startswith(INGEST_PREFIXES):
                    self._refresh()
                    return self._ingest_api(method, path, query)
                self.close_connection = True
                self._json({"error": "not found"}, 404)
            except Exception as exc:   # database or Kubernetes API down: 503, never a traceback with data
                log("api.error", level="error", path=path, error=type(exc).__name__)
                self._json({"error": f"service unavailable ({type(exc).__name__})"}, 503)

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def do_DELETE(self) -> None:
            self._route("DELETE")

    return Handler


def serve(app: App) -> int:
    server = ThreadingHTTPServer(("0.0.0.0", app.cfg.http_port), make_handler(app))
    server.daemon_threads = True
    stop = threading.Event()

    def shutdown(*_: Any) -> None:
        if not stop.is_set():
            stop.set()
            app.ingest.stop()
            app.inbox.stop()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log("api.listening", port=app.cfg.http_port)
    server.serve_forever()
    return 0
