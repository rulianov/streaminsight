"""ts-analysis API: the analysis routes of the monolith (app.py), same shapes, status codes and error texts.

The handler SUBCLASSES the unmodified streamscope ApiHandler and reuses _psi_export, _send, _json, _request_json, _query
unchanged. Branches for the routed paths are copied from do_GET/do_POST/do_DELETE (line references in docs/design/cycle6-ts-analysis.md
section 1). Analyses with an ID below TA_ID_BASE belong to legacy-core: they are merged into the list and forwarded.
"""
from __future__ import annotations

import json
import os
import signal
import threading
import time
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from typing import Any

import psycopg
from streamscope import pestable
from streamscope.app import ApiHandler
from streamscope.tsdetect import is_mpegts

from . import events
from .adapters import Files, MetaCache, StoreAdapter, list_item, merge_rows
from .config import Config
from .legacy import LegacyClient, LegacyUnavailable, parse_rows
from .log import log

MAX_BODY = 1 << 20
SERVED_BY = "ts-analysis"
IN_USE_REASON = "wait for the running analysis to finish before deleting this capture"
PRUNE_EVERY_S = 3600
OWNER_TIMEOUT_S = 10.0
# Cycle 27: same refusal (status and text) as the monolith's analyze_async; TS is recognised by content (baseline streamscope.tsdetect).
NOT_TS_REASON = "Transport analysis needs an MPEG-TS file (a transport stream with 188- or 192-byte packets, whatever the file extension)"


class OwnerUnavailable(Exception):
    """A history owner (TA_DB_OWNERS) did not purge. Carries the partial result for the 502 body."""

    def __init__(self, name: str, partial: dict[str, Any]) -> None:
        super().__init__(name)
        self.name, self.partial = name, partial


@dataclass
class Context:
    store: Any
    files: Files
    adapter: StoreAdapter
    meta: MetaCache
    legacy: LegacyClient | None
    id_base: int
    owners: tuple[tuple[str, str, LegacyClient], ...] = ()      # (name, table, client) of the history owners to purge on scope=all


def make_context(cfg: Config, store: Any, meta: MetaCache | None = None) -> Context:
    meta = meta or MetaCache(cfg.files_url)
    files = Files(cfg.media_roots, None, cfg.pq_dir, cfg.cache_dir)
    adapter = StoreAdapter(store, meta)
    files.store = adapter
    owners = tuple((o["name"], o["table"], LegacyClient(o["url"])) for o in cfg.db_owners)
    return Context(store, files, adapter, meta, LegacyClient(cfg.legacy_url) if cfg.legacy_url else None, cfg.id_base, owners)


def make_handler(ctx: Context) -> type[ApiHandler]:
    class Handler(ApiHandler):
        server_version = "ts-analysis"
        manager = ctx.files

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True          # the body is not read; do not reuse the connection
            return ApiHandler._request_json(self)

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            super().end_headers()

        def _guard(self, fn: Any, caught: tuple[type[BaseException], ...]) -> None:
            started, self._status = time.time(), 0
            try:
                fn()
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except LegacyUnavailable as exc:
                log("legacy.unavailable", level="warning", error=str(exc)[:200])
                self._json({"error": "legacy-core unavailable"}, 502)
            except OwnerUnavailable as exc:
                self._json({"error": f"{exc.name} is unavailable; records were partly deleted, retry",
                            "deleted": exc.partial.get("deleted", {})}, 502)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                self._json({"error": "database unavailable"}, 503)
            path = self.path.split("?", 1)[0]
            if path not in ("/healthz", "/readyz"):
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        def _relay(self, status: int, headers: dict[str, str], body: bytes) -> None:
            out = {k: v for k, v in headers.items() if k not in ("Content-Type", "Content-Length")}
            out["X-SI-Upstream"] = "legacy-core"
            if self.command == "HEAD" and "Content-Length" in headers:
                # legacy answers HEAD with the size of the body it would send; the relay has no body, so pass the header through
                self.send_response(status)
                self.send_header("Content-Type", headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", headers["Content-Length"])
                for name, value in out.items():
                    self.send_header(name, value)
                self.end_headers()
                return
            self._send(body, headers.get("Content-Type", "application/json"), status, out)

        def _forward(self, body: bytes | None = None) -> None:
            if ctx.legacy is None:
                raise LegacyUnavailable("forwarding is disabled")
            self._relay(*ctx.legacy.forward(self.command, self.path, body, self.headers.get("Accept-Encoding")))

        # ------------------------------------------------------------------ GET
        def do_GET(self) -> None:
            self._guard(self._get, (KeyError, ValueError, OSError, json.JSONDecodeError, StopIteration))

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                try:
                    ctx.store.ping()
                except psycopg.Error as exc:
                    self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
                else:
                    self._json({"status": "ready"})
            elif path == "/api/analyses":
                self._list(query)
            elif path.startswith("/api/analysis/") and path.endswith(("/psi.xml", "/psi.bin")):
                if int(path.split("/")[3]) >= ctx.id_base or ctx.legacy is None:
                    self._psi_export(path, query)
                else:
                    self._forward()
            elif path.startswith("/api/analysis/") and path.endswith("/pes-table"):
                if int(path.split("/")[3]) >= ctx.id_base or ctx.legacy is None:
                    self._pes_table(path, query)
                else:
                    self._forward()
            elif path.startswith("/api/analysis/"):
                analysis_id = int(path.rsplit("/", 1)[-1])
                if analysis_id >= ctx.id_base or ctx.legacy is None:
                    item = ctx.adapter.analysis(analysis_id)
                    if item and item.get("result"):
                        item = {**item, "result": pestable.public_result(item["result"])}
                    self._json(item or {"error": "not found"}, 200 if item else 404)
                else:
                    self._forward()
            elif path == "/v1/analyses":
                status = query.get("status")
                if status not in (None, "", "queued", "running"):
                    raise ValueError("status must be queued or running")
                self._json(ctx.store.active(status or None, query.get("path")))
            elif path == "/v1/analyses/stats":
                self._json({"running": ctx.store.active_count()})
            elif path == "/v1/in-use":
                file_path = query.get("path")
                if not file_path:
                    raise ValueError("path is required")
                self._json({"in_use": bool(ctx.store.active(path=file_path)), "reason": IN_USE_REASON})
            else:
                self.send_error(404)        # the monolith falls through to its static handler: plain 404

        def _list(self, query: dict[str, str]) -> None:
            since = float(query["since"]) if "since" in query else None
            limit = min(int(query.get("limit", 500)), 5000)
            raw_query = self.path.split("?", 1)[1] if "?" in self.path else ""
            own: list[dict[str, Any]] | None
            try:
                own = [list_item(r, ctx.meta) for r in ctx.store.rows(since, limit)] if limit != 0 else []
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                own = None
            legacy_body: bytes | None = None
            legacy_rows: list[dict[str, Any]] = []
            if ctx.legacy is not None:
                try:
                    legacy_body = ctx.legacy.list(raw_query)
                    legacy_rows = parse_rows(legacy_body)
                except LegacyUnavailable as exc:
                    log("legacy.unavailable", level="warning", error=str(exc)[:200])
                    legacy_body = None
                    if own is None:
                        self._json({"error": "database unavailable"}, 503)
                        return
            elif own is None:
                self._json({"error": "database unavailable"}, 503)
                return
            # _send_json_bytes (monolith 0.16): gzip over GZIP_MIN_BYTES when the client accepts it, like the monolith's _json
            if own is None:
                self._send_json_bytes(legacy_body or b"[]", 200, {"X-SI-Partial": "ts-analysis"})
            elif ctx.legacy is not None and legacy_body is None:
                self._send_json_bytes(json.dumps(own, separators=(",", ":"), default=str).encode(), 200,
                                      {"X-SI-Partial": "legacy-core"})
            elif not own and legacy_body is not None:
                self._send_json_bytes(legacy_body)     # parity: byte for byte (before compression)
            else:
                self._json(merge_rows(own, legacy_rows, limit))

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            self._guard(self._post, (KeyError, TypeError, ValueError, OSError))

        def _post(self) -> None:
            path, _ = self._query()
            if path == "/api/analyze":
                self._json({"analysis_id": self._submit(self._request_json()["path"])}, 202)
            elif path == "/v1/analyses":
                self._json({"id": self._submit(self._request_json()["path"])}, 202)
            elif path == "/v1/admin/purge":
                self._purge(self._request_json())
            else:
                self._json({"error": "not found"}, 404)

        def _purge(self, data: dict[str, Any]) -> None:
            """1.2.0, the history-owner contract of alarm/scte35/metrics-service: delete this service's OWN finished rows (legacy ids are not touched;
            legacy-core is purged by its own `DELETE /api/database`). 409 while any own row is queued or running (nothing deleted)."""
            if data.get("confirmation") != "DELETE":
                raise ValueError("type DELETE to confirm purge")
            if data.get("scope") != "all":
                raise ValueError("scope must be all")
            before = data.get("before_ts")
            if before is not None and (isinstance(before, bool) or not isinstance(before, (int, float))):
                raise ValueError("before_ts must be a number")
            deleted = ctx.store.purge_before(before)
            if deleted is None:
                self._json({"error": "wait for running analyses to finish before clearing the database"}, 409)
            else:
                self._json({"deleted": {"analyses": deleted}})

        def _submit(self, value: Any) -> int:
            file_path = ctx.files.resolve_media(value)       # unchanged legacy resolve (analyze_async)
            if not is_mpegts(file_path):
                raise ValueError(NOT_TS_REASON)             # cycle 27: 400, as analyze_async
            return ctx.store.create(str(file_path))

        # ------------------------------------------------------------------ DELETE
        def do_DELETE(self) -> None:
            self._guard(self._delete, (KeyError, TypeError, ValueError, OSError))

        def _delete(self) -> None:
            if self.path != "/api/database":
                self._json({"error": "not found"}, 404)
                return
            data = self._request_json()
            if data.get("confirmation") != "DELETE":
                raise ValueError("type DELETE to confirm database cleanup")
            scope = data.get("scope")
            if scope not in {"all", "analysis", "stream"}:
                raise ValueError("scope must be all, analysis or stream")
            if scope == "stream":
                stream_id = data.get("stream_id")
                if not isinstance(stream_id, str) or not stream_id:
                    raise ValueError("select an input")
                self._forward(json.dumps(data).encode())
                return
            analysis_id = data.get("analysis_id") if scope == "analysis" else None
            if scope == "analysis" and (type(analysis_id) is not int or analysis_id < 1):
                raise ValueError("select a valid analysis record")
            if scope == "analysis":
                if analysis_id < ctx.id_base:
                    if ctx.legacy is None:
                        raise ValueError("analysis record does not exist")
                    self._forward(json.dumps(data).encode())
                    return
                outcome = ctx.store.delete_one(analysis_id)
                if outcome == "missing":
                    raise ValueError("analysis record does not exist")
                if outcome == "active":
                    raise ValueError("wait for this analysis to finish before deleting it")
                self._json({"deleted": {"analyses": 1}})
                return
            # scope == all: own active rows block; legacy first; own rows only after legacy answered 200
            if ctx.store.active_count():
                raise ValueError("wait for running analyses to finish before clearing the database")
            started = time.time()
            if ctx.legacy is None:
                result: dict[str, Any] = {"deleted": {"analyses": ctx.store.delete_all()}}
            else:
                status, headers, body = ctx.legacy.forward("DELETE", self.path, json.dumps(data).encode())
                if status != 200:
                    self._relay(status, headers, body)
                    return
                result = json.loads(body)
                result.setdefault("deleted", {})["analyses"] = result["deleted"].get("analyses", 0) + ctx.store.delete_all()
            self._purge_owners(result, started)
            self._json(result)

        def _purge_owners(self, result: dict[str, Any], started: float) -> None:
            """Cycle 8 (TA_DB_OWNERS): after legacy and the own rows are gone, ask every other history owner to drop its native rows.
            Only rows older than the request start are purged (before_ts). A failing owner stops the loop with a 502 that names it and
            reports what was deleted so far; the purge is idempotent, so the retry the message asks for is safe."""
            body = json.dumps({"confirmation": "DELETE", "scope": "all", "before_ts": started}).encode()
            for name, table, client in ctx.owners:
                try:
                    status, _, payload = client.request("POST", "/v1/admin/purge", body, read_timeout=OWNER_TIMEOUT_S)
                    if status != 200:
                        raise LegacyUnavailable(f"{name} answered {status}")
                    count = int(json.loads(payload).get("deleted", {}).get(table, 0))
                except (LegacyUnavailable, ValueError, TypeError, AttributeError) as exc:
                    log("owner.purge_failed", level="error", owner=name, error=str(exc)[:200])
                    raise OwnerUnavailable(name, result) from exc
                result.setdefault("deleted", {})[table] = result["deleted"].get(table, 0) + count

    return Handler


class Reaper(threading.Thread):
    """Re-queue (or fail) running rows whose worker stopped heartbeating, and prune old rows once an hour.
    Idempotent and serialised by a PostgreSQL advisory lock, so every API replica can run it."""

    def __init__(self, store: Any, cfg: Config) -> None:
        super().__init__(name="reaper", daemon=True)
        self.store, self.cfg = store, cfg
        self.halt = threading.Event()
        self.last_prune = 0.0

    def once(self) -> tuple[list[int], list[int]]:
        producer = f"ts-analysis@{self.cfg.version}"
        result = self.store.reap(self.cfg.stale_s, self.cfg.max_attempts,
                                 lambda i, p, err: events.failure_events(i, p, err, producer))
        requeued, failed = result or ([], [])
        for analysis_id in requeued:
            log("job.requeued", level="warning", id=analysis_id, reason="worker heartbeat stale")
        for analysis_id in failed:
            log("job.failed", level="error", id=analysis_id, reason="worker stopped unexpectedly, attempts used up")
        if time.time() - self.last_prune >= PRUNE_EVERY_S:
            self.last_prune = time.time()
            pruned = self.store.prune(self.cfg.retention_days)
            if pruned:
                log("analyses.pruned", count=pruned)
        return requeued, failed

    def run(self) -> None:
        while not self.halt.wait(self.cfg.reap_interval_s):
            try:
                self.once()
            except Exception as exc:
                log("reaper.error", level="error", error=str(exc).strip()[:300])


def serve(cfg: Config, store: Any) -> int:
    if os.environ.get("TA_AUTO_MIGRATE") == "1":
        log("migrate.done", schema_version=store.migrate())
    ctx = make_context(cfg, store)
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(ctx))
    httpd.daemon_threads = True
    reaper = Reaper(store, cfg)
    reaper.start()
    publisher = outbox = None
    if cfg.nats_url:
        from .outbox import NatsPublisher, OutboxPublisher
        publisher = NatsPublisher(cfg.nats_url)
        outbox = OutboxPublisher(store, publisher)
        outbox.start()

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, media_roots=list(cfg.media_roots), legacy=bool(cfg.legacy_url),
        nats=bool(cfg.nats_url), id_base=cfg.id_base)
    httpd.serve_forever()
    reaper.halt.set()
    if outbox:
        outbox.halt.set()
    if publisher:
        publisher.close()
    return 0
