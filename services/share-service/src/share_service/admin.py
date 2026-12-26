"""The second port: `/api/shares` (the Gateway may send only this path here) and the health checks. Never the public page."""
from __future__ import annotations

from http.server import ThreadingHTTPServer
from typing import Any

from streamscope import share
from streamscope.app import ApiHandler

from . import __version__
from .config import Config


class _Settings:
    settings = {"access_log": False}


def make_handler(cfg: Config, store: share.ShareStore, source: Any) -> type:
    shown = {"port": cfg.public_port, "public_url": cfg.public_url,
             "admin_hosts": cfg.admin_hosts}

    class Handler(ApiHandler):
        server_version = "share-service"
        manager = _Settings()
        timeout = 60

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _route(self, method: str) -> None:
            path, _ = self._query()
            try:
                if method == "GET" and path == "/healthz":
                    self._json({"status": "ok", "version": __version__})
                elif method == "GET" and path == "/readyz":
                    ready = cfg.data_dir.is_dir()
                    self._json({"status": "ready" if ready else "unavailable"}, 200 if ready else 503)
                elif not share.serve(self, store, source, shown, method, path):
                    self.close_connection = True
                    self._json({"error": "not found"}, 404)
            except OSError:
                self.close_connection = True
                self._json({"error": "a service or the share store is unavailable"}, 503)
            except (KeyError, TypeError, ValueError) as exc:
                self.close_connection = True
                self._json({"error": str(exc)}, 400)

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def do_DELETE(self) -> None:
            self._route("DELETE")

        do_HEAD = do_GET

        def do_PATCH(self) -> None:
            self._route("PATCH")

        def do_OPTIONS(self) -> None:
            self._route("OPTIONS")

    return Handler


def admin_server(cfg: Config, store: share.ShareStore, source: Any) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((cfg.bind, cfg.admin_port), make_handler(cfg, store, source))
    server.daemon_threads = True
    return server
