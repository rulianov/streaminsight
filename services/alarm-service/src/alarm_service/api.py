"""alarm-service API: the /api/alarms* routes of the monolith (app.py:155-165, 211-225, 500-557), same shapes, status codes and
error texts, plus the additive /v1 API (design sections 1 and 4) and the episodes of streamscope.api_ext (2.2.0).

The handler SUBCLASSES the unmodified streamscope ApiHandler: `_alarm_report` (list / summary / timeline) is inherited unchanged
and talks to `manager.store`, which is the PgStore. The facets and `/api/alarms` branches are copied verbatim from do_GET.
"""
from __future__ import annotations

import json
import signal
import threading
import time
from dataclasses import dataclass
from typing import Any

import psycopg
import psycopg_pool
from streamscope import alarm_search, incident_api
from streamscope.api_ext import EPISODE_PATHS, alarm_episodes
from streamscope.app import ApiHandler

from . import counts, report
from .channels import Channels
from .config import Config
from .httpserver import make_server, take_accept_delay
from .legacy import LegacyClient, LegacyUnavailable
from .log import log
from .metrics import Metrics

MAX_BODY = 1 << 20
SERVED_BY = "alarm-service"
MAX_ACK_IDS = 10_000
FILTER_KEYS = {"since", "stream_id", "stream_ids", "code", "codes", "priority", "priorities", "pid"}


class Manager:
    """The part of MonitorManager that ApiHandler._alarm_report touches."""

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
    return Context(store, Manager(store), legacy, cfg.legacy_fallback and legacy is not None, metrics or Metrics("alarms_api_"), cfg)


def _split(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if v not in (None, "")]
    return [item for item in (value or "").split(",") if item]


def list_filters(query: dict[str, str]) -> dict[str, Any]:
    """Verbatim from ApiHandler._alarm_report (app.py:501-524): the same parsing and the same error texts."""
    now = time.time()
    until = float(query["until"]) if query.get("until") else now
    since = float(query["since"]) if query.get("since") else until - 60 * float(query.get("minutes", 15))
    if since >= until:
        raise ValueError("time range is empty")
    split = lambda key: [item for item in (query.get(key) or "").split(",") if item]
    return {
        "since": since, "until": until, "stream_id": query.get("stream_id"), "stream_ids": split("stream_ids"),
        "code": query.get("code"), "priority": int(query["priority"]) if query.get("priority") else None,
        "pid": int(query["pid"]) if query.get("pid") else None, "codes": split("codes"),
        "priorities": [int(p) for p in split("priorities")],
    }


def ack_filters(data: dict[str, Any]) -> dict[str, Any]:
    """Body filter of POST /v1/alarms/ack: list filters plus a REQUIRED `until` (a bulk ack never touches later alarms)."""
    filt = data["filter"]
    if not isinstance(filt, dict) or set(filt) - FILTER_KEYS:
        raise ValueError("filter may contain only " + ", ".join(sorted(FILTER_KEYS)))
    if "until" not in data or isinstance(data["until"], bool) or not isinstance(data["until"], (int, float)):
        raise ValueError("until is required with filter")
    since = filt.get("since", 0)
    if isinstance(since, bool) or not isinstance(since, (int, float)):
        raise ValueError("since must be a number")
    out: dict[str, Any] = {"since": float(since), "until": float(data["until"]),
                           "stream_id": filt.get("stream_id"), "code": filt.get("code"),
                           "stream_ids": _split(filt.get("stream_ids")), "codes": _split(filt.get("codes")),
                           "priority": int(filt["priority"]) if filt.get("priority") not in (None, "") else None,
                           "pid": int(filt["pid"]) if filt.get("pid") not in (None, "") else None,
                           "priorities": [int(p) for p in _split(filt.get("priorities"))]}
    for key in ("stream_id", "code"):
        if out[key] is not None and not isinstance(out[key], str):
            raise ValueError(f"{key} must be a string")
    return out


BUSY = {"error": "database busy; try again"}
OPEN_PATHS = ("/healthz", "/readyz", "/metrics")


def make_handler(ctx: Context) -> type[ApiHandler]:
    limit = ctx.cfg.http_max_inflight
    inflight = threading.BoundedSemaphore(limit) if limit > 0 else None
    channels = Channels(ctx.cfg)

    class Handler(ApiHandler):
        server_version = "alarm-service"
        manager = ctx.manager

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True          # the body is not read; do not reuse the connection
            data = ApiHandler._request_json(self)
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        _t_req: float | None = None
        _accept = 0.0

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            if code == 503:        # EVERY 503 the pod sends, whatever the path (1.1.2): count it and time it from the start of the handler
                ctx.metrics.inc("http_503_total")
                if self._t_req is not None:
                    ctx.metrics.observe("http_503_seconds", time.monotonic() - self._t_req)
            super().send_response(code, message)

        def _note_503(self, reason: str) -> None:
            ctx.metrics.inc(f'http_503_by_reason_total{{reason="{reason}"}}')

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            if self._t_req is not None:                       # the client subtracts these from its total to see what happened outside the handler
                self.send_header("X-SI-Handler-Ms", f"{(time.monotonic() - self._t_req) * 1000:.1f}")
                self.send_header("X-SI-Accept-Delay-Ms", f"{self._accept * 1000:.1f}")
            super().end_headers()

        def _busy(self, error: dict[str, str]) -> None:
            body = json.dumps(error, separators=(",", ":")).encode()
            self._send(body, "application/json", 503, {"Cache-Control": "no-store", "Retry-After": "1"})

        def _guard(self, fn: Any, caught: tuple[type[BaseException], ...]) -> None:
            self._t_req = time.monotonic()
            self._accept = take_accept_delay()      # charged to the first request of a connection only
            path = self.path.split("?", 1)[0]
            if inflight is None or path in OPEN_PATHS:
                self._guarded(fn, caught, path)
            elif inflight.acquire(blocking=False):
                try:
                    self._guarded(fn, caught, path)
                finally:
                    inflight.release()
            else:
                self._status = 503
                ctx.metrics.inc("http_rejected_inflight_total")
                self._note_503("inflight")
                self._busy({"error": "too many requests in flight; try again"})

        def _guarded(self, fn: Any, caught: tuple[type[BaseException], ...], path: str) -> None:
            started, self._status = time.time(), 0
            begin = getattr(ctx.store, "begin_request", None)
            if begin is not None:
                begin(self._accept)
            try:
                fn()
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except LegacyUnavailable as exc:
                log("legacy.unavailable", level="warning", error=str(exc)[:200])
                self._json({"error": "legacy-core unavailable"}, 502)
            except psycopg_pool.PoolTimeout:
                ctx.metrics.inc("db_pool_timeouts_total")
                ctx.metrics.observe("busy_503_seconds", time.time() - started)      # server side; compare with the client's max 503 time (accept queue vs pool wait)
                self._note_503("pool")
                self._busy(BUSY)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                ctx.metrics.inc("db_errors_total")
                self._db_down(path)
            finally:
                end = getattr(ctx.store, "end_request", None)
                if end is not None:
                    end()
            if path not in ("/healthz", "/readyz", "/metrics"):
                ctx.metrics.inc("http_requests_total")
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        def _db_down(self, path: str) -> None:
            """Legacy paths fall back to legacy-core while AL_LEGACY_FALLBACK is true (default until cycle 16)."""
            if ctx.fallback and ctx.legacy is not None and self.command in ("GET", "HEAD") and path.startswith("/api/alarms"):
                try:
                    self._relay(*ctx.legacy.request(self.command, self.path, None, read_timeout=10.0))
                    ctx.metrics.inc("legacy_fallback_total")
                    return
                except LegacyUnavailable as exc:
                    log("legacy.unavailable", level="warning", error=str(exc)[:200])
            self._note_503("db")
            self._json({"error": "database unavailable"}, 503)

        def _relay(self, status: int, headers: dict[str, str], body: bytes) -> None:
            out = {k: v for k, v in headers.items() if k not in ("Content-Type", "Content-Length")}
            out["X-SI-Upstream"] = "legacy-core"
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
            self._guard(self._get, (KeyError, ValueError, OSError, json.JSONDecodeError, StopIteration))

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                try:
                    ctx.store.ready()          # a fully borrowed pool is BUSY, not unready
                except psycopg.Error as exc:
                    self._note_503("readyz")
                    self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
                else:
                    self._json({"status": "ready"})
            elif path == "/metrics":
                self._pool_gauges()
                self._send(ctx.metrics.render().encode(), "text/plain; version=0.0.4")
            elif path in ("/api/alarms/list", "/api/alarms/summary", "/api/alarms/timeline", "/api/alarms/spans"):
                self._json(self._alarm_report(path.rsplit("/", 1)[-1], query))
            elif path in EPISODE_PATHS:
                self._json(alarm_episodes(ctx.store, query))
            elif path in alarm_search.PATHS:
                alarm_search.serve(self, ctx.store, path, query)
            elif incident_api.is_path(path) or path == "/v1/incidents" or path.startswith("/v1/incidents/"):
                unversioned = "/api/" + path[len("/v1/"):] if path.startswith("/v1/") else path
                incident_api.serve(self, ctx.store, channels.context, "GET", unversioned, query)
            elif path == "/api/alarms/facets":
                self._json(ctx.store.alarm_facets(float(query["since"]) if query.get("since") else None))
            elif path == "/api/alarms":
                since = float(query["since"]) if "since" in query else None
                limit = min(int(query.get("limit", 500)), 5000)
                self._json(ctx.store.rows("alarms", query.get("stream_id"), since, limit))
            elif path == "/v1/alarms":
                self._v1_list(query)
            elif path in ("/v1/alarms/summary", "/v1/alarms/timeline"):
                self._json(self._alarm_report(path.rsplit("/", 1)[-1], query))
            elif path == "/v1/alarms/facets":
                self._json(ctx.store.alarm_facets(float(query["since"]) if query.get("since") else None))
            elif path == "/v1/alarms/stats":
                self._stats()
            elif path == "/v1/alarms/report":
                self._report(query)
            elif path == "/v1/alarms/counts":
                self._counts(query)
            else:
                self.send_error(404)        # the monolith falls through to its static handler: plain 404

        def _pool_gauges(self) -> None:
            stats = getattr(ctx.store, "pool_stats", None)
            if stats is None:
                return
            s = stats()
            for key in ("size", "in_use", "waiting", "max"):
                ctx.metrics.set(f"db_pool_{key}", s[key])

        def _v1_list(self, query: dict[str, str]) -> None:
            filters = list_filters(query)
            limit = min(int(query.get("limit", 2000)), 10000)
            if limit < 0:
                raise ValueError("limit must not be negative")
            ack = query.get("acknowledged")
            if ack not in (None, "", "0", "1"):
                raise ValueError("acknowledged must be 0 or 1")
            origin = query.get("origin")
            if origin not in (None, "", "legacy", "probe"):
                raise ValueError("origin must be legacy or probe")
            before = int(query["before_id"]) if query.get("before_id") else None
            items = ctx.store.v1_list(filters, limit, int(ack) if ack else None, origin or None, before)
            self._json({"items": items, "next_before_id": items[-1]["id"] if limit and len(items) == limit else None})

        def _stats(self) -> None:
            stats = ctx.store.stats()
            meta = stats.pop("meta")
            status = json.loads(meta.get("ingest_status") or "{}")
            stale = bool(status) and time.time() - status.get("updated", 0) > 30
            self._json({
                "rows": stats["rows"], "legacy_rows": stats["legacy_rows"],
                "window_start_ts": float(meta["window_start_ts"]) if meta.get("window_start_ts") else None,
                "last_seq": stats["last_seq"], "stream_last_seq": status.get("stream_last_seq"),
                "ingest_lag_s": status.get("ingest_lag_s"), "ingest_lag_messages": status.get("ingest_lag_messages"),
                "ingest_status_stale": stale,
                "last_antientropy_at": float(meta["last_antientropy_at"]) if meta.get("last_antientropy_at") else None,
                "mismatched_blocks": status.get("mismatched_blocks")})

        def _counts(self, query: dict[str, str]) -> None:
            """Cycle 22 (cluster-internal, read by report-service): alarm counts per source, 15-minute bucket, code and priority."""
            sources, start, end = counts.parse(query)
            out = ctx.store.alarm_counts(sources, start, end, ctx.cfg.retention_days, query.get("reasons") == "1")
            self._json({"from": start, "to": end, "step": 900, "columns": ["source", "bucket", "code", "priority", "n"], **out})

        def _report(self, query: dict[str, str]) -> None:
            fmt = query.get("format", "xlsx")
            if fmt not in report.CONTENT_TYPES:
                raise ValueError("format must be xlsx, xls or csv")
            filters = list_filters(query)
            limit = min(int(query.get("limit") or report.MAX_ROWS), report.MAX_ROWS)
            body = report.build(fmt, ctx.store.alarm_list(filters, limit), ctx.store.alarm_summary(filters))
            self._send(body, report.CONTENT_TYPES[fmt], 200, {
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{report.filename(filters["since"], filters["until"], fmt)}"'})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            self._guard(self._post, (KeyError, TypeError, ValueError, OSError))

        def _post(self) -> None:
            path, query = self._query()
            if incident_api.serve(self, ctx.store, channels.context, "POST", path, query):
                return
            if path in ("/v1/alarms/ack", "/v1/alarms/unack"):
                self._ack(self._request_json(), path.endswith("/ack"))
            elif path == "/v1/admin/resync":
                ctx.store.set_meta("resync_requested", repr(time.time()))
                self._json({"requested": True}, 202)
            elif path == "/v1/admin/purge":
                self._purge(self._request_json())
            else:
                self._json({"error": "not found"}, 404)

        def _ack(self, data: dict[str, Any], acknowledge: bool) -> None:
            by = data.get("by")
            if by is not None and (not isinstance(by, str) or len(by) > 200):
                raise ValueError("by must be a string of at most 200 characters")
            if ("ids" in data) == ("filter" in data):
                raise ValueError("send either ids or filter")
            if "ids" in data:
                ids = data["ids"]
                if not isinstance(ids, list) or not ids or len(ids) > MAX_ACK_IDS \
                        or not all(type(i) is int and i > 0 for i in ids):
                    raise ValueError(f"ids must be a list of 1 to {MAX_ACK_IDS} positive integers")
                count = ctx.store.ack(ids=ids, by=by, acknowledged=acknowledge)
            else:
                count = ctx.store.ack(filters=ack_filters(data), by=by, acknowledged=acknowledge)
            self._json({"acknowledged" if acknowledge else "unacknowledged": count})

        def _purge(self, data: dict[str, Any]) -> None:
            if data.get("confirmation") != "DELETE":
                raise ValueError("type DELETE to confirm purge")
            scope = data.get("scope")
            if scope not in ("all", "stream"):
                raise ValueError("scope must be all or stream")
            stream_id = data.get("stream_id")
            if scope == "stream" and (not isinstance(stream_id, str) or not stream_id):
                raise ValueError("select an input")
            before = data.get("before_ts")
            if before is not None and (isinstance(before, bool) or not isinstance(before, (int, float))):
                raise ValueError("before_ts must be a number")
            self._json({"deleted": {"alarms": ctx.store.purge_native(stream_id if scope == "stream" else None, before)},
                        "note": "only probe-origin alarms are deleted; legacy rows mirror legacy-core"})

        # ------------------------------------------------------------------ DELETE
        def do_DELETE(self) -> None:
            self._guard(lambda: self._json({"error": "not found"}, 404), (KeyError, TypeError, ValueError, OSError))

    return Handler


def serve(cfg: Config, store: Any) -> int:
    ctx = make_context(cfg, store)
    httpd = make_server(("0.0.0.0", cfg.http_port), make_handler(ctx), cfg.http_backlog)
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
    log("api.listening", port=cfg.http_port, legacy_fallback=ctx.fallback, nats=bool(cfg.nats_url))
    httpd.serve_forever()
    if outbox:
        outbox.halt.set()
    if publisher:
        publisher.close()
    return 0

