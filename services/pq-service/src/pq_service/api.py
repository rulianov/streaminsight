"""pq-api: the /api/pq/* routes of the monolith (app.py do_GET / do_POST / do_DELETE), same shapes and errors."""
from __future__ import annotations

import json
import os
import re
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import psycopg

from .adapters import Catalog
from .config import Config
from .log import log
from .reports import ReportCatalog

MAX_BODY = 1 << 20
JOB_ID_PATH = r"[0-9a-f-]+"
SERVED_BY = "pq-service"
REPORT_PATH = r"[0-9a-f-]+"
TEMPLATE_PATH = r"[a-z0-9-]+"
# reports are self-contained pages: no script and no outbound request, even when opened inline
REPORT_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"


def make_handler(catalog: Catalog, store: Any, cfg: Config,
                 reports: ReportCatalog | None = None) -> type[BaseHTTPRequestHandler]:
    reports = reports or ReportCatalog(catalog, store, cfg)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "pq-service"

        # ---------------------------------------------------------------- helpers (as app.py ApiHandler)
        def log_message(self, fmt: str, *args: object) -> None:   # structured request log in _finish
            pass

        def handle(self) -> None:
            try:
                super().handle()
            except (ConnectionResetError, BrokenPipeError, TimeoutError):
                pass

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            super().end_headers()

        def _send(self, body: bytes, content_type: str, status: int = 200,
                  headers: dict[str, str] | None = None) -> None:
            self._status = status
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {"Cache-Control": "no-store"}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data: object, status: int = 200) -> None:
            self._send(json.dumps(data, separators=(",", ":"), default=str).encode(), "application/json", status)

        def _request_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY:
                self.close_connection = True      # the body is not read
                raise ValueError("request body too large")
            return json.loads(self.rfile.read(length) or b"{}")

        def _query(self) -> tuple[str, dict[str, str]]:
            parsed = urlparse(self.path)
            return parsed.path, {k: v[0] for k, v in parse_qs(parsed.query).items()}

        def _guard(self, started: float, fn: Any) -> None:
            self._status = 0
            try:
                fn()
            except (KeyError, TypeError, ValueError, OSError, AttributeError, json.JSONDecodeError) as exc:
                self._json({"error": str(exc)}, 400)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                self._json({"error": "database unavailable"}, 503)
            path = urlparse(self.path).path
            if path not in ("/healthz", "/readyz"):
                log("http", method=self.command, path=path, status=self._status,
                    ms=round((time.time() - started) * 1000, 1))

        # ---------------------------------------------------------------- routes
        def do_GET(self) -> None:
            self._guard(time.time(), self._get)

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                self._ready()
            elif path == "/v1/in-use":
                self._json(catalog.in_use(query.get("path")))
            elif path.startswith("/v1/cache/"):               # cycle 24: PQ results for Admin > Maintenance
                from .cache import handle
                status, out = handle(catalog, cfg, "GET", path, None)
                self._json(out, status)
            elif path == "/v1/moved":                      # cycle 21 inbox fix: {"path": current path or null}
                moved = catalog.moved_path(query.get("path"))
                self._json({"path": str(moved) if moved else None})
            elif path == "/api/pq/files":
                self._json(catalog.files())
            elif path == "/api/pq/probe":
                self._json(catalog.probe(query.get("path")))
            elif path == "/api/pq/jobs":
                self._json(catalog.list())
            elif re.fullmatch(rf"/api/pq/jobs/{JOB_ID_PATH}/csv", path):
                name, body = catalog.csv(path.split("/")[4])
                self._send(body, "text/csv; charset=utf-8", headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
                    "Cache-Control": "no-store"})
            elif re.fullmatch(rf"/api/pq/jobs/{JOB_ID_PATH}", path):
                self._json(catalog.get(path.rsplit("/", 1)[-1]))
            # ---- cycle 20 W6: reports (docs/design/cycle20-w6-report-api.md)
            elif path == "/api/pq/reports/capabilities":
                self._json(reports.capabilities())
            elif path == "/api/pq/report-templates":
                self._json(reports.templates())
            elif path == "/api/pq/reports":
                self._json(reports.list())
            elif re.fullmatch(rf"/api/pq/reports/{REPORT_PATH}/download", path):
                self._download(path.split("/")[4], query)
            elif re.fullmatch(rf"/api/pq/reports/{REPORT_PATH}", path):
                self._json(reports.get(path.rsplit("/", 1)[-1]))
            else:
                self._status = 404
                self.send_error(404)     # the monolith falls through to its static handler: plain 404

        def _download(self, report_id: str, query: dict[str, str]) -> None:
            fmt = query.get("format", "html")
            try:
                file, item = reports.file(report_id, fmt)
            except FileNotFoundError as exc:
                self._json({"error": str(exc)}, 404)
                return
            inline = query.get("inline") == "1" and fmt == "html"
            self._send(file.read_bytes(), item["mime"], headers={
                "Content-Disposition": ("inline" if inline else "attachment") + "; filename*=UTF-8''"
                                       + quote(item["name"], safe=""),
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": REPORT_CSP})

        def _ready(self) -> None:
            try:
                store.ping()
                if not os.access(cfg.results_dir, os.W_OK):
                    raise OSError("results directory is not writable")
            except (psycopg.Error, OSError) as exc:
                self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
            else:
                self._json({"status": "ready"})

        def do_POST(self) -> None:
            self._guard(time.time(), self._post)

        def _post(self) -> None:
            path, _ = self._query()
            if path == "/api/pq/jobs":
                self._json(catalog.submit(self._request_json()), 202)
            # ---- cycle 21 inbox fix (internal, not routed by the gateway): media-ingest's InboxWatcher relocate hook
            elif path.startswith("/v1/cache/"):
                from .cache import handle
                status, out = handle(catalog, cfg, "POST", path, self._request_json())
                self._json(out, status)
            elif path == "/v1/relocate/check":
                self._json(catalog.relocate_check(self._request_json()))
            elif path == "/v1/relocate":
                self._json(catalog.relocate(self._request_json()))
            elif path == "/api/pq/report-templates":
                self._json(reports.save_template(self._request_json()), 201)
            elif path == "/api/pq/reports":
                self._json(reports.create(self._request_json()), 202)
            elif path == "/api/pq/reports/preview":
                self._send(reports.preview(self._request_json()), "text/html; charset=utf-8",
                           headers={"Cache-Control": "no-store", "Content-Security-Policy": REPORT_CSP})
            else:
                self._json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            self._guard(time.time(), self._delete)

        def _delete(self) -> None:
            if re.fullmatch(rf"/api/pq/jobs/{JOB_ID_PATH}", self.path):
                self._json(catalog.delete(self.path.rsplit("/", 1)[-1]))
            elif re.fullmatch(rf"/api/pq/batches/{JOB_ID_PATH}", self.path):
                self._json(catalog.delete_batch(self.path.rsplit("/", 1)[-1]))
            elif re.fullmatch(rf"/api/pq/report-templates/{TEMPLATE_PATH}", self.path):
                self._json(reports.delete_template(self.path.rsplit("/", 1)[-1]))
            elif re.fullmatch(rf"/api/pq/reports/{REPORT_PATH}", self.path):
                self._json(reports.delete(self.path.rsplit("/", 1)[-1]))
            else:
                self._json({"error": "not found"}, 404)

        def do_PUT(self) -> None:
            self._guard(time.time(), self._put)

        def _put(self) -> None:
            if re.fullmatch(rf"/api/pq/batches/{JOB_ID_PATH}", self.path):
                self._json(catalog.rename_batch(self.path.rsplit("/", 1)[-1], self._request_json()))
            elif re.fullmatch(rf"/api/pq/report-templates/{TEMPLATE_PATH}", self.path):
                self._json(reports.save_template(self._request_json(), self.path.rsplit("/", 1)[-1]))
            elif re.fullmatch(rf"/api/pq/reports/{REPORT_PATH}", self.path):
                self._json(reports.pin(self.path.rsplit("/", 1)[-1], self._request_json()))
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
        for job_id in requeued:
            log("job.requeued", level="warning", id=job_id, reason="worker heartbeat stale")
        for job_id in failed:
            log("job.failed", level="error", id=job_id, reason="worker stopped unexpectedly, attempts used up")
        if hasattr(self.store, "reap_reports"):      # cycle 20 W6: the report queue has the same reaper
            r_requeued, r_failed = self.store.reap_reports(self.cfg.stale_s, self.cfg.max_attempts)
            for report_id in r_requeued:
                log("report.requeued", level="warning", id=report_id, reason="worker heartbeat stale")
            for report_id in r_failed:
                log("report.failed", level="error", id=report_id, reason="worker stopped unexpectedly")
        return requeued, failed

    def run(self) -> None:
        while not self.halt.wait(self.cfg.reap_interval_s):
            try:
                self.once()
            except Exception as exc:
                log("reaper.error", level="error", error=str(exc).strip()[:300])


def serve(cfg: Config, store: Any) -> int:
    if os.environ.get("PQ_AUTO_MIGRATE") == "1":
        log("migrate.done", schema_version=store.migrate())
    catalog = Catalog(cfg.roots_paths(), cfg.cache_exclude, store, cfg.results_dir)
    catalog.threads = cfg.threads
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(catalog, store, cfg))
    httpd.daemon_threads = True
    reaper = Reaper(store, cfg)
    reaper.start()

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, roots=[label for label, _ in cfg.roots])
    httpd.serve_forever()
    reaper.halt.set()
    return 0
