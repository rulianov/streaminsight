"""scte35-service API: GET /api/scte35 and GET /api/scte35/facets of the monolith (app.py:167-191), same JSON bytes, status codes and
error texts, plus the additive /v1/scte35 API (design sections 1 and 7).

The handler SUBCLASSES the unmodified streamscope ApiHandler and copies only the two do_GET branches; the query logic sits in
PgStore.scte35_list / scte35_facets (verbatim post-filter loop and Counter code of the baseline Store).
"""
from __future__ import annotations

import base64
import gzip
import json
import re
import math
import signal
import socket
import threading
import time
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
from streamscope import scte35_watch
from streamscope.app import ApiHandler

from . import counts
from .config import Config
from .legacy import LegacyClient, LegacyUnavailable
from .log import log
from .metrics import Metrics

MAX_BODY = 1 << 20
SERVED_BY = "scte35-service"
STATUS_GRACE_S = 10.0           # two ingest status periods
PARTIAL = "scte35-native"          # X-SI-Partial value of a legacy-core fallback answer
GZIP_MIN_BYTES = 32 << 10           # = streamscope.app.GZIP_MIN_BYTES (cycle 23 U5)
GET_ERRORS = (KeyError, ValueError, OSError, json.JSONDecodeError, StopIteration)
V1_ORIGINS = ("legacy", "analysis", "probe")
V1_KINDS = ("live", "file")


class Manager:
    """The part of MonitorManager the inherited ApiHandler code touches (nothing, for the two branches copied here)."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.settings = {"access_log": False}


@dataclass
class Context:
    store: Any
    manager: Manager
    legacy: LegacyClient | None
    fallback: bool
    metrics: Metrics
    cfg: Config


def make_context(cfg: Config, store: Any, metrics: Metrics | None = None) -> Context:
    legacy = LegacyClient(cfg.legacy_url) if cfg.legacy_url else None
    return Context(store, Manager(store), legacy, cfg.legacy_fallback and legacy is not None, metrics or Metrics("scte35_api_"), cfg)


# ---------------------------------------------------------------------- /v1 helpers (strict validation)
def _finite(query: dict[str, str], key: str, default: float | None = None) -> float | None:
    raw = query.get(key)
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{key} must be a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite")
    return value


def _int(query: dict[str, str], key: str) -> int | None:
    raw = query.get(key)
    if raw in (None, ""):
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{key} must be an integer") from None
    if not -(2 ** 63) <= value < 2 ** 63:
        raise ValueError(f"{key} is out of range")
    return value


def _flag(query: dict[str, str], key: str) -> bool | None:
    raw = query.get(key)
    if raw in (None, ""):
        return None
    if raw not in ("0", "1"):
        raise ValueError(f"{key} must be 0 or 1")
    return raw == "1"


def v1_filters(query: dict[str, str]) -> dict[str, Any]:
    pid = _int(query, "pid")
    if pid is not None and not -(2 ** 31) <= pid < 2 ** 31:
        raise ValueError("pid is out of range")
    origin, kind = query.get("origin") or None, query.get("kind") or None
    if origin is not None and origin not in V1_ORIGINS:
        raise ValueError("origin must be legacy, analysis or probe")
    if kind is not None and kind not in V1_KINDS:
        raise ValueError("kind must be live or file")
    for key in ("stream_id", "command", "q", "segmentation"):
        if "\x00" in (query.get(key) or ""):
            raise ValueError(f"{key} must not contain NUL")
    return {"since": _finite(query, "since", 0.0), "until": _finite(query, "until", time.time() + 60),
            "stream_id": query.get("stream_id") or None, "command": query.get("command") or None,
            "event_id": _int(query, "event_id"), "pid": pid, "immediate": _flag(query, "immediate"),
            "out_of_network": _flag(query, "out_of_network"), "segmentation": query.get("segmentation") or None,
            "q": query.get("q") or None, "crc_bad": _flag(query, "crc_bad") is True, "origin": origin, "kind": kind,
            "analysis_id": _int(query, "analysis_id")}


def encode_cursor(ts: float, row_id: int) -> str:
    return base64.urlsafe_b64encode(f"{ts!r}:{row_id}".encode()).decode().rstrip("=")


def decode_cursor(value: str) -> tuple[float, int]:
    try:
        ts, row_id = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode().rsplit(":", 1)
        parsed = float(ts), int(row_id)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("before is not a valid cursor") from None
    if not math.isfinite(parsed[0]):
        raise ValueError("before is not a valid cursor")
    return parsed


def make_handler(ctx: Context) -> type[ApiHandler]:
    class Handler(ApiHandler):
        server_version = "scte35-service"
        manager = ctx.manager
        static_root = Path("/nonexistent-static-root")      # every unknown path ends in the baseline's send_error(404)

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)        # headers and body leave in one send anyway
            except OSError:
                pass

        _pending_body: bytes | None = None

        def _send(self, body: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
            """ApiHandler._send with the same status line, headers and body bytes, but the body goes out in the same send() as the headers
            (one syscall and one TCP segment train instead of two writes)."""
            self._pending_body = body if self.command != "HEAD" else None
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {"Cache-Control": "no-store"}).items():
                self.send_header(name, value)
            self.end_headers()
            self._pending_body = None

        def flush_headers(self) -> None:
            if self._pending_body is not None and hasattr(self, "_headers_buffer"):
                self._headers_buffer.append(self._pending_body)
                self._pending_body = None
            super().flush_headers()

        # ApiHandler._accepts_gzip / _send_json_bytes of the monolith (cycle 23 U5), copied so that a BASELINE without them gzips the same.
        def _accepts_gzip(self) -> bool:
            for part in (self.headers.get("Accept-Encoding") or "").split(","):
                coding, _, params = part.strip().partition(";")
                if coding.strip().lower() in ("gzip", "x-gzip"):
                    key, _, value = params.replace(" ", "").partition("=")
                    try:
                        return key.lower() != "q" or float(value) > 0
                    except ValueError:
                        return False
            return False

        def _send_json_bytes(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
            out = {"Cache-Control": "no-store", **(headers or {})}
            if len(body) > GZIP_MIN_BYTES:
                out["Vary"] = "Accept-Encoding"
                if self._accepts_gzip():
                    body = gzip.compress(body, 5, mtime=0)
                    out["Content-Encoding"] = "gzip"
            self._send(body, "application/json", status, out)

        def _json(self, data: object, status: int = 200, headers: dict[str, str] | None = None) -> None:
            self._send_json_bytes(json.dumps(data, separators=(",", ":"), default=str).encode(), status, headers)

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True          # the body is not read; do not reuse the connection
            data = ApiHandler._request_json(self)
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            super().end_headers()

        def _guard(self, fn: Any, caught: tuple[type[BaseException], ...], path: str) -> None:
            started, self._status = time.time(), 0
            try:
                fn()
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except LegacyUnavailable as exc:
                log("legacy.unavailable", level="warning", error=str(exc)[:200])
                self._json({"error": "legacy-core unavailable"}, 502)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                ctx.metrics.inc("db_errors_total")
                self._db_down(path)
            if path not in ("/healthz", "/readyz", "/metrics"):
                ctx.metrics.inc("http_requests_total")
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        def _db_down(self, path: str) -> None:
            """Legacy paths fall back to legacy-core while SC_LEGACY_FALLBACK is true (default until cycle 16)."""
            if ctx.fallback and ctx.legacy is not None and self.command in ("GET", "HEAD") and path.startswith("/api/scte35") \
                    and path != scte35_watch.PATH:               # legacy-core does not supervise these channels
                try:
                    self._relay(*ctx.legacy.request(self.command, self.path, None, read_timeout=10.0))
                    ctx.metrics.inc("legacy_fallback_total")
                    return
                except LegacyUnavailable as exc:
                    log("legacy.unavailable", level="warning", error=str(exc)[:200])
            self._json({"error": "database unavailable"}, 503)

        def _relay(self, status: int, headers: dict[str, str], body: bytes) -> None:
            out = {k: v for k, v in headers.items() if k not in ("Content-Type", "Content-Length")}
            out["X-SI-Upstream"] = "legacy-core"
            out["X-SI-Partial"] = PARTIAL            # no native rows, and history older than the bridge window
            if self.command == "HEAD" and "Content-Length" in headers:
                self.send_response(status)
                self.send_header("Content-Type", headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", headers["Content-Length"])
                for name, value in out.items():
                    self.send_header(name, value)
                self.end_headers()
                return
            self._send(body, headers.get("Content-Type", "application/json"), status, out)

        # ------------------------------------------------------------------ GET
        def do_GET(self) -> None:
            path, query = self._query()             # outside the guard, as in the monolith
            self._guard(lambda: self._get(path, query), GET_ERRORS, path)

        do_HEAD = do_GET

        def _get(self, path: str, query: dict[str, str]) -> None:
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                try:
                    ctx.store.ping()
                except psycopg.Error as exc:
                    self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
                else:
                    self._json({"status": "ready"})
            elif path == "/metrics":
                self._send(ctx.metrics.render().encode(), "text/plain; version=0.0.4")
            # ---- the legacy branches, copied from ApiHandler.do_GET (facets, list with fields=summary, one event: cycle 23 U5)
            elif path == scte35_watch.PATH:
                self._json(scte35_watch.view(ctx.store.watch_states()))
            elif path == "/api/scte35/facets":
                self._json(self.manager.store.scte35_facets())
            elif path == "/api/scte35":
                number = lambda key: float(query[key]) if query.get(key) else None
                filters = {
                    "since": number("since"),
                    "until": number("until"),
                    "stream_id": query.get("stream_id"),
                    "command": query.get("command"),
                    "pid": query.get("pid"),
                    "immediate": query.get("immediate"),
                    "out_of_network": query.get("out_of_network"),
                    "segmentation": query.get("segmentation"),
                    "q": query.get("q"),
                    "crc_bad": query.get("crc_bad") == "1",
                    "event_id": (
                        int(query["event_id"]) if query.get("event_id") else None
                    ),
                }
                fields = query.get("fields") or None
                if fields not in (None, "summary"):
                    raise ValueError("fields must be summary")
                meta: dict[str, Any] = {}
                body = self.manager.store.scte35_list_body(
                    filters, min(int(query.get("limit", 2000)), 10000), fields, meta
                )
                self._send_json_bytes(body, headers={"X-SI-Truncated": "1"} if meta.get("truncated") else None)
            elif re.fullmatch(r"/api/scte35/[0-9]{1,18}", path):
                item = self.manager.store.scte35_event(int(path.rsplit("/", 1)[-1]))
                self._json(item or {"error": "SCTE-35 event not found"}, 200 if item else 404)
            # ---- additive /v1
            elif path == "/v1/scte35/events":
                self._v1_events(query)
            elif path.startswith("/v1/scte35/events/"):
                self._v1_event(path.rsplit("/", 1)[-1])
            elif path == "/v1/scte35/facets":
                since, until = _finite(query, "since", 0.0), _finite(query, "until", time.time() + 60)
                self._json(ctx.store.v1_facets(since, until))
            elif path == "/v1/scte35/stats":
                self._stats()
            elif path == "/v1/scte35/counts":
                sources, start, end = counts.parse(query)       # cycle 22 (cluster-internal, read by report-service)
                self._json({"from": start, "to": end, "step": 900, "columns": ["source", "bucket", "command", "n"],
                            "rows": ctx.store.scte35_counts(sources, start, end, ctx.cfg.retention_days)})
            elif path.startswith("/v1/"):
                self._json({"error": "not found"}, 404)
            else:
                self._static(path)              # the baseline's fall-through: send_error(404) for every unknown path

        def _v1_events(self, query: dict[str, str]) -> None:
            filters = v1_filters(query)
            raw_limit = query.get("limit")
            try:
                limit = 500 if raw_limit in (None, "") else int(raw_limit)
            except ValueError:
                raise ValueError("limit must be an integer") from None
            if not 1 <= limit <= 10000:
                raise ValueError("limit must be between 1 and 10000")
            after = decode_cursor(query["before"]) if query.get("before") else None
            items = ctx.store.v1_events(filters, limit + 1, after)
            more = len(items) > limit
            items = items[:limit]
            self._json({"items": items, "next": encode_cursor(items[-1]["ts"], items[-1]["id"]) if more else None})

        def _v1_event(self, raw: str) -> None:
            try:
                row_id = int(raw)
            except ValueError:
                raise ValueError("id must be an integer") from None
            if not -(2 ** 63) <= row_id < 2 ** 63:
                raise ValueError("id is out of range")
            item = ctx.store.v1_event(row_id)
            self._json(item or {"error": "not found"}, 200 if item else 404)

        def _stats(self) -> None:
            stats = ctx.store.stats()
            meta = stats.pop("meta")
            status = json.loads(meta.get("ingest_status") or "{}")
            age = max(0.0, time.time() - status.get("updated", 0)) if status else 0.0
            stale = bool(status) and age > 30
            lag_s = status.get("ingest_lag_s")
            if lag_s is not None and age > STATUS_GRACE_S:
                # the ingest writes its status every 5 s; while it cannot reach PostgreSQL the stored value is frozen, so the lag
                # keeps growing with the age of the status (cycle 8 finding F3)
                lag_s = round(lag_s + age - STATUS_GRACE_S, 3)
            self._json({
                "rows": stats["rows"], "legacy_rows": stats["legacy_rows"], "native_rows": stats["native_rows"],
                "window_start_ts": float(meta["window_start_ts"]) if meta.get("window_start_ts") else None,
                "last_seq": stats["last_seq"], "stream_last_seq": status.get("stream_last_seq"),
                "ingest_lag_s": lag_s, "ingest_lag_messages": status.get("ingest_lag_messages"),
                "ingest_status_stale": stale,
                "last_antientropy_at": float(meta["last_antientropy_at"]) if meta.get("last_antientropy_at") else None,
                "mismatched_blocks": status.get("mismatched_blocks"),
                "native_gap_messages": status.get("native_gap_messages", 0),
                "gap_stream_messages": status.get("gap_stream_messages", 0)})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            self._guard(lambda: self._post(path), (KeyError, TypeError, ValueError, OSError), path)

        def _post(self, path: str) -> None:
            if path == "/v1/admin/resync":
                ctx.store.set_meta("resync_requested", repr(time.time()))
                self._json({"requested": True}, 202)
            elif path == "/v1/admin/purge":
                self._purge(self._request_json())
            else:
                self._json({"error": "not found"}, 404)

        def _purge(self, data: dict[str, Any]) -> None:
            if data.get("confirmation") != "DELETE":
                raise ValueError("type DELETE to confirm purge")
            scope = data.get("scope")
            if scope not in ("all", "stream", "analysis"):
                raise ValueError("scope must be all, stream or analysis")
            stream_id = data.get("stream_id")
            if scope == "stream" and (not isinstance(stream_id, str) or not stream_id or "\x00" in stream_id):
                raise ValueError("select an input")
            analysis_id = data.get("analysis_id")
            if scope == "analysis" and (type(analysis_id) is not int or analysis_id < 1):
                raise ValueError("select a valid analysis record")
            before = data.get("before_ts")
            if before is not None and (isinstance(before, bool) or not isinstance(before, (int, float)) or not math.isfinite(before)):
                raise ValueError("before_ts must be a number")
            deleted = ctx.store.purge_native(stream_id if scope == "stream" else None, before,
                                             analysis_id if scope == "analysis" else None)
            self._json({"deleted": {"scte35": deleted},
                        "note": "only native rows are deleted; legacy rows mirror legacy-core"})

        # ------------------------------------------------------------------ DELETE
        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            self._guard(lambda: self._json({"error": "not found"}, 404), (KeyError, TypeError, ValueError, OSError), path)

    return Handler


def serve(cfg: Config, store: Any) -> int:
    ctx = make_context(cfg, store)
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(ctx))
    httpd.daemon_threads = True

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, legacy_fallback=ctx.fallback)
    httpd.serve_forever()
    return 0
