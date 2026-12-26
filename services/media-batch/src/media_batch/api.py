"""media-batch API: the /api/media/{align,captions,jobs} and /api/audio routes of the monolith (app.py), same shapes,
status codes and error texts. The HTTP helpers are the monolith's own ApiHandler functions, called unbound."""
from __future__ import annotations

import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import psycopg
from streamscope import evidence
from streamscope.app import ApiHandler

from .adapters import Service
from .config import Config
from .log import log

MAX_BODY = 1 << 20
SERVED_BY = "media-batch"
CAPTION_PREFIX = "/api/media/captions/"
JOBS_PREFIX = "/api/media/jobs/"


def make_handler(service: Service, store: Any, cfg: Config, owner: Any = None,
                 packages: Any = None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "media-batch"

        # ---- the monolith's helpers, unmodified (app.py ApiHandler)
        _send = ApiHandler._send
        _json = ApiHandler._json
        # cycle 23 W3: _json sends through these (gzip of bodies over 32 KiB when the client accepts it)
        _send_json_bytes = ApiHandler._send_json_bytes
        _accepts_gzip = ApiHandler._accepts_gzip
        _query = ApiHandler._query
        _serve_file = ApiHandler._serve_file
        # cycle 24: _serve_file opens the file once and streams through these (no is_file-then-open race)
        if hasattr(ApiHandler, "_serve_handle"):
            _serve_handle = ApiHandler._serve_handle
            _serve_open = ApiHandler._serve_open
        _legacy_request_json = ApiHandler._request_json

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True          # the body is not read; do not reuse the connection
            return self._legacy_request_json()

        def log_message(self, fmt: str, *args: object) -> None:   # structured request log in _guard
            pass

        def handle(self) -> None:
            try:
                super().handle()
            except (ConnectionResetError, BrokenPipeError, TimeoutError):
                pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            super().end_headers()

        def _guard(self, fn: Any, extra: tuple[type[BaseException], ...] = ()) -> None:
            started, self._status = time.time(), 0
            try:
                fn()
            except (KeyError, TypeError, ValueError, OSError, AttributeError, json.JSONDecodeError, *extra) as exc:
                self._json({"error": str(exc)}, 400)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                self._json({"error": "database unavailable"}, 503)
            path = self.path.split("?", 1)[0]
            if path not in ("/healthz", "/readyz"):
                log("http", method=self.command, path=path, status=self._status,
                    ms=round((time.time() - started) * 1000, 1))

        # ---- routes
        def do_GET(self) -> None:
            self._guard(self._get, (StopIteration,))

        do_HEAD = do_GET

        def _evidence(self, method: str) -> bool:
            """2.3.0: /api/evidence*, the routes of streamscope.evidence over the services (media_batch.evidence)."""
            path, query = self._query()
            return packages is not None and evidence.serve(self, packages, method, path, query)

        def _get(self) -> None:
            path, query = self._query()
            if self._evidence("GET"):
                return
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                self._ready()
            elif path == "/api/audio":
                self._json(service.audio_levels(query.get("path") or ""))
            elif path.startswith(JOBS_PREFIX):
                self._json(service.jobs.status(path.rsplit("/", 1)[-1]))
            elif path.startswith(CAPTION_PREFIX):
                parts = path.split("/")
                if len(parts) != 6:
                    raise ValueError("invalid caption export path")
                self._serve_file(service.jobs.artifact(parts[4], parts[5]), "application/octet-stream", download=True)
            elif path.startswith("/v1/cache/"):
                self._cache("GET", path)
            else:
                self.send_error(404)       # the monolith falls through to its static handler: plain 404

        def _cache(self, method: str, path: str) -> None:
            from . import cache
            body = self._request_json() if method in ("POST", "PUT") else None
            status, out = cache.handle(owner, cfg, store, method, path, body)
            self._json(out, status)

        def do_PUT(self) -> None:
            self._guard(self._put)

        def _put(self) -> None:
            path = self._query()[0]
            if self._evidence("PUT"):
                return
            if path.startswith("/v1/cache/"):
                self._cache("PUT", path)
            else:
                self._json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            self._guard(self._delete)

        def _delete(self) -> None:
            if not self._evidence("DELETE"):
                self.close_connection = True
                self._json({"error": "not found"}, 404)

        def _ready(self) -> None:
            try:
                store.ping()
                if not os.access(cfg.cache_dir, os.W_OK):
                    raise OSError("cache directory is not writable")
            except (psycopg.Error, OSError) as exc:
                self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
            else:
                self._json({"status": "ready"})

        def do_POST(self) -> None:
            self._guard(self._post)

        def _post(self) -> None:
            path, _ = self._query()
            if self._evidence("POST"):
                return
            if path == "/api/media/align":
                self._json(service.align(self._request_json()), 202)
            elif path == "/api/media/captions":
                self._json(service.captions(self._request_json()), 202)
            elif path == "/api/audio":
                data = self._request_json()
                self._json(service.audio_levels(data.get("path") or "", start=True, force=bool(data.get("force"))), 202)
            elif path.startswith("/v1/cache/"):
                self._cache("POST", path)
            else:
                self._json({"error": "not found"}, 404)

    return Handler


class Reaper(threading.Thread):
    """Re-queue (or fail) running jobs whose worker stopped heartbeating. Idempotent: both replicas run it."""

    def __init__(self, store: Any, cfg: Config) -> None:
        super().__init__(name="reaper", daemon=True)
        self.store, self.cfg = store, cfg
        self.halt = threading.Event()

    def once(self) -> tuple[list[str], list[str]]:
        requeued, failed = self.store.reap(self.cfg.stale_s, self.cfg.max_attempts)
        for key in requeued:
            log("job.requeued", level="warning", key=key, reason="worker heartbeat stale")
        for key in failed:
            log("job.failed", level="error", key=key, reason="worker stopped unexpectedly, attempts used up")
        return requeued, failed

    def run(self) -> None:
        while not self.halt.wait(self.cfg.reap_interval_s):
            try:
                self.once()
            except Exception as exc:
                log("reaper.error", level="error", error=str(exc).strip()[:300])


def serve(cfg: Config, store: Any) -> int:
    if os.environ.get("MB_AUTO_MIGRATE") == "1":
        log("migrate.done", schema_version=store.migrate())
    for sub in ("media-jobs", "audio"):
        try:
            (cfg.cache_path / sub).mkdir(parents=True, exist_ok=True)
        except OSError as exc:                # /readyz reports an unwritable cache; the pod stays out of rotation
            log("cache.mkdir", level="error", error=str(exc))
    service = Service(cfg.media_roots, cfg.cache_dir, store, cfg.queue_limit, cfg.pq_dir)
    from . import cache
    owner = cache.start_owner(cfg)          # cycle 24: catalog + leader-elected cleaner
    from . import evidence as packages_of
    packages = packages_of.make(cfg, service.files)
    if packages is not None:
        packages.watch()                    # automatic saving: idle while the setting is off; a shared claim for two replicas
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(service, store, cfg, owner, packages))
    httpd.daemon_threads = True
    reaper = Reaper(store, cfg)
    reaper.start()

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, media_roots=list(cfg.media_roots))
    httpd.serve_forever()
    reaper.halt.set()
    if owner is not None:
        owner.stop()
    return 0
