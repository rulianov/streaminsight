"""metrics-service API: GET /api/streams/{id}/{series,bitrates,srt} and GET /api/metrics of the monolith (app.py:208-253), same JSON bytes,
status codes and error texts, plus the additive /v1/metrics API (design sections 1 and 4)
and GET /api/learn-normal/{id} (2.6.0, streamscope/profiles.py).

The handler SUBCLASSES the unmodified streamscope ApiHandler and copies only the four do_GET branches; the history merge is the verbatim
MonitorManager code (manager.py) over the PostgreSQL StoreAdapter (store.PgStore) and the live adapters (live.py).
"""
from __future__ import annotations

import json
import math
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import psycopg_pool
from streamscope import profiles
from streamscope.app import ApiHandler, history_window
from streamscope.reporting import channel_history
from streamscope import channel_settings, link_loss

from . import channels, reports
from . import schema as S
from .config import Config
from .http_client import HttpClient, Unavailable
from .httpserver import make_server, take_accept_delay
from .live import LiveSources, UpstreamError
from .log import log
from .manager import HistoryManager
from .metrics import Metrics

MAX_BODY = 1 << 20
SERVED_BY = "metrics-service"
GET_ERRORS = (KeyError, ValueError, OSError, json.JSONDecodeError, StopIteration)
MAX_V1_ROWS = 10_000


@dataclass
class Context:
    store: Any
    manager: HistoryManager
    legacy: HttpClient | None
    fallback: bool
    metrics: Metrics
    cfg: Config
    live: LiveSources
    registry: channels.Registry


def make_context(cfg: Config, store: Any, metrics: Metrics | None = None, live: Any = None) -> Context:
    metrics = metrics or Metrics("metrics_api_")
    legacy = HttpClient(cfg.legacy_url) if cfg.legacy_url else None
    registry = channels.Registry(HttpClient(cfg.registry_url) if cfg.registry_url else None)
    probe = HttpClient(cfg.probe_url) if cfg.probe_url else None
    live = live or LiveSources(cfg, store, legacy, probe, metrics)
    return Context(store, HistoryManager(store, live), legacy, cfg.legacy_fallback and legacy is not None, metrics, cfg, live, registry)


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


BUSY_TEXT = "database busy; try again"
OPEN_PATHS = ("/healthz", "/readyz", "/metrics")


def make_handler(ctx: Context) -> type[ApiHandler]:
    limit = ctx.cfg.http_max_inflight
    inflight = threading.BoundedSemaphore(limit) if limit > 0 else None

    class Handler(ApiHandler):
        server_version = "metrics-service"
        manager = ctx.manager
        static_root = Path("/nonexistent-static-root")      # every unknown path ends in the baseline's send_error(404)

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        _pending_body: bytes | None = None

        def _send(self, body: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
            """ApiHandler._send with the same status line, headers and body bytes; the body leaves in the same send() as the headers."""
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

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True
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
            if ctx.store.used_rollup():
                self.send_header("X-SI-Approximate", "rollup-1m")
            super().end_headers()

        def _busy(self, text: str) -> None:
            body = json.dumps({"error": text}, separators=(",", ":")).encode()
            self._send(body, "application/json", 503, {"Cache-Control": "no-store", "Retry-After": "1"})

        def _guard(self, fn: Any, caught: tuple[type[BaseException], ...], path: str) -> None:
            self._t_req = time.monotonic()
            self._accept = take_accept_delay()      # charged to the first request of a connection only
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
                self._busy("too many requests in flight; try again")

        def _guarded(self, fn: Any, caught: tuple[type[BaseException], ...], path: str) -> None:
            started, self._status = time.time(), 0
            ctx.store.begin_request(self._accept)
            try:
                fn()
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except UpstreamError as exc:
                self._send(exc.body, exc.content_type, exc.status)
            except Unavailable as exc:
                log("upstream.unavailable", level="warning", error=str(exc)[:200])
                self._note_503("upstream")
                self._json({"error": UNAVAILABLE_TEXT}, 503)
            except psycopg_pool.PoolTimeout:
                ctx.metrics.inc("db_pool_timeouts_total")
                ctx.metrics.observe("busy_503_seconds", time.time() - started)      # server side; compare with the client's max 503 time (accept queue vs pool wait)
                self._note_503("pool")
                self._busy(BUSY_TEXT)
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
            """Legacy paths fall back to legacy-core while MS_LEGACY_FALLBACK is true (default until cycle 16)."""
            if ctx.fallback and ctx.legacy is not None and self.command in ("GET", "HEAD") and (path.startswith("/api/streams/") or path == "/api/metrics"):
                try:
                    status, headers, body = ctx.legacy.request(self.command, self.path, None, read_timeout=10.0)
                    out = {"X-SI-Upstream": "legacy-core"}
                    self._send(body, headers.get("Content-Type", "application/json"), status, {"Cache-Control": "no-store", **out})
                    ctx.metrics.inc("legacy_fallback_total")
                    return
                except Unavailable as exc:
                    log("legacy.unavailable", level="warning", error=str(exc)[:200])
            self._note_503("db")
            self._json({"error": "database unavailable"}, 503)

        # ------------------------------------------------------------------ GET
        def _pool_gauges(self) -> None:
            stats = getattr(ctx.store, "pool_stats", None)
            if stats is not None:
                s = stats()
                for key in ("size", "in_use", "waiting", "max"):
                    ctx.metrics.set(f"db_pool_{key}", s[key])

        def do_GET(self) -> None:
            path, query = self._query()             # outside the guard, as in the monolith
            self._guard(lambda: self._get(path, query), GET_ERRORS, path)

        do_HEAD = do_GET

        def _get(self, path: str, query: dict[str, str]) -> None:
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
            # ---- the four legacy branches, copied from ApiHandler.do_GET (app.py:208-253)
            elif path == "/api/metrics":
                table = path.rsplit("/", 1)[-1]
                since = float(query["since"]) if "since" in query else None
                limit = min(int(query.get("limit", 500)), 5000)
                rows = self.manager.store.rows(
                    table, query.get("stream_id"), since, limit
                )
                self._json(rows)
            elif path.startswith("/api/streams/") and path.endswith("/srt"):
                since, until = history_window(query)
                self._json(self.manager.srt_report(path.split("/")[3], since, until))
            elif path.startswith("/api/streams/") and path.endswith(("/series", "/bitrates")) and query.get("format") == "columns":
                self._history_columns(path, query)          # the Timeline's format: the shared code of app.py
            elif path.startswith("/api/streams/") and path.endswith("/series"):
                since, until = history_window(query, 3600)
                bucket = max(1, int((until - since) / 900))
                self._json(
                    {
                        "bucket_s": bucket,
                        "rows": self.manager.store.metric_series(
                            path.split("/")[3], since, bucket, until
                        ),
                    }
                )
            elif path.startswith("/api/streams/") and path.endswith("/bitrates"):
                since, until = history_window(query, 600)
                self._json(self.manager.bitrate_history(path.split("/")[3], int(until - since), since, until))
            elif profiles.serve_learn(self, self._learn_samples, "GET", path, query):    # 2.6.0: "learn normal"
                pass
            elif path == channel_history.PATH:             # 2.5.0: the single application's route module, on PostgreSQL
                hours, ids = channel_history.parse(query)
                self._json(reports.channel_history_data(ctx.store, hours, ids, configured=ctx.registry.ids()))
            elif path == link_loss.PATH:                   # 2.8.0: the single application's route module, on PostgreSQL
                self._link_loss(query)
            elif path == "/v1/admin/removed":                  # cluster-internal: not in the HTTPRoute
                with ctx.store._conn() as conn:
                    self._json({"removed": channels.removed(conn)})
            # ---- additive /v1
            elif path.startswith("/v1/metrics/sources/") and path.endswith("/series"):
                self._v1_series(path.split("/")[4], query)
            elif path == "/v1/metrics/stats":
                self._stats()
            elif path in ("/v1/reports/data", "/v1/reports/states", "/v1/reports/aggregates"):
                self._report_data(path.rsplit("/", 1)[-1], query)
            elif path == "/v1/reports/status":
                self._report_status()
            elif path == "/v1/reports/sources":
                self._json({"sources": ctx.store.source_ids()})          # every source with telemetry (report-service pages "all inputs" by it)
            elif path.startswith("/v1/"):
                self._json({"error": "not found"}, 404)
            else:
                self._static(path)              # the baseline's fall-through: send_error(404) for every unknown path

        def _link_loss(self, query: dict[str, str]) -> None:
            now = time.time()
            channel, since, until, step = link_loss.parse(query, now)
            configured, url = ctx.registry.lookup(channel)
            if configured is False:
                self._json({"error": "unknown input"}, 404)
                return
            with ctx.store._conn() as conn:
                gone = channels.removed(conn).get(channel, 0.0)
            protocol = None if url is None else link_loss.protocol_of(url)
            self._json(link_loss.report(ctx.store, channel, protocol, since, until, step, now, gone))

        def _learn_samples(self, channel: str, since: float, until: float) -> list[tuple]:
            if ctx.registry.known(channel) is False:
                raise channel_settings.UnknownChannel(channel)
            return ctx.store.learn_samples(channel, since, until)

        def _v1_series(self, source_id: str, query: dict[str, str]) -> None:
            until = _finite(query, "until", time.time())
            since = _finite(query, "since", until - 3600)
            if since < 0 or until <= since or until - since > 30 * 86400:
                raise ValueError("choose a valid time window of up to 30 days")
            step = _finite(query, "step", float(max(1, int((until - since) / 900))))
            if step < 1 or step != int(step):
                raise ValueError("step must be a whole number of seconds, at least 1")
            if (until - since) / step > MAX_V1_ROWS:
                raise ValueError(f"the window has more than {MAX_V1_ROWS} steps; raise step")
            fields = [f for f in (query.get("fields") or "").split(",") if f] or [c for c, _ in S.SERIES_COLUMNS]
            unknown = [f for f in fields if f not in dict(S.SERIES_COLUMNS)]
            if unknown:
                raise ValueError(f"unknown field {unknown[0]}")
            if ctx.store.source_key(source_id) is None:
                self._json({"error": "unknown source"}, 404)
                return
            rows = ctx.store.metric_series(source_id, since, int(step), until)
            self._json({"source_id": source_id, "step_s": int(step), "fields": fields,
                        "rows": [[r["t"]] + [r[f] for f in fields] for r in rows]})

        def _report_data(self, kind: str, query: dict[str, str]) -> None:
            """Cycle 22 (cluster-internal, read by report-service): report intervals and 15-minute rows with the live tail (design 5.2).
            `step` other than 900 is refused (the aggregation to hours/days in a zone is report-service's)."""
            if query.get("step") not in (None, "", "900"):
                raise ValueError("step must be 900 (15-minute rows)")
            start, end = reports.parse_range(query)
            parts = {"data": ("intervals", "buckets"), "states": ("intervals",), "aggregates": ("buckets",)}[kind]
            out = reports.report_data(ctx.store, reports.parse_sources(query.get("sources")), start, end, parts=parts)
            if kind == "states":
                out.pop("buckets")
            elif kind == "aggregates":
                out.pop("intervals")
                out.pop("last_sample")
            self._json({"from": start, "to": end, "step": 900, **out})

        def _report_status(self) -> None:
            with ctx.store._conn() as conn:
                state = reports.backfill_state(conn, time.time())
                first = conn.execute("SELECT min(start) FROM report_intervals").fetchone()[0]
                cursors = conn.execute("SELECT min(value), max(value) FROM report_meta WHERE key LIKE 'live:%'").fetchone()
            self._json({"backfill": state, "data_from": first, "live_cursor_min": cursors[0], "live_cursor_max": cursors[1],
                        "retention_days": ctx.cfg.report_retention_days, "enabled": ctx.cfg.report_enabled})

        def _stats(self) -> None:
            stats = ctx.store.stats()
            meta = stats["meta"]
            status = meta.get("ingest_status") or {}
            age = max(0.0, time.time() - status.get("updated", 0)) if status else 0.0
            lag_s = status.get("lag_s")
            if lag_s is not None and age > 10.0:
                lag_s = round(lag_s + age - 10.0, 3)            # the writer writes its status every 5 s; a frozen one keeps growing
            self._json({"ingest": {"last_seq": stats["last_seq"], "stream_last_seq": status.get("stream_last_seq"),
                                   "lag_messages": status.get("lag_messages"), "lag_s": lag_s,
                                   "status": "stale" if status and age > 30 else "degraded" if status and (status.get("dead_letter") or {}).get("count") else
                                             "ok" if status else "unknown",
                                   "dead_letter": status.get("dead_letter") or {"count": 0, "last_seq": None}},
                        "window_start": meta.get("window_start_ts"), "raw_floor": meta.get("raw_floor"),
                        "rollup_watermark": meta.get("rollup_watermark"), "sources": stats["sources"], "rows_by_table": stats["counts"]})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            self._guard(lambda: self._post(path), (KeyError, TypeError, ValueError, OSError), path)

        def _post(self, path: str) -> None:
            if path == "/v1/admin/resync":
                ctx.store.set_meta("resync_requested", True)
                self._json({"requested": True}, 202)
            elif path == "/v1/admin/removed":
                data = self._request_json()
                source_id = data.get("source_id")
                if not isinstance(source_id, str) or not source_id or len(source_id) > 512 or "\x00" in source_id:
                    raise ValueError("source_id must be a non-empty string")
                with ctx.store._conn() as conn:
                    channels.mark_removed(conn, source_id, time.time())
                self._json({"recorded": True})
            elif path == "/v1/admin/purge":
                data = self._request_json()
                if data.get("confirmation") != "DELETE":
                    raise ValueError("type DELETE to confirm purge")
                scope = data.get("scope")
                if scope not in ("all", "stream"):
                    raise ValueError("scope must be all or stream")
                stream_id = data.get("stream_id")
                if scope == "stream" and (not isinstance(stream_id, str) or not stream_id or "\x00" in stream_id):
                    raise ValueError("select an input")
                deleted = ctx.store.purge(stream_id if scope == "stream" else None)
                report = getattr(ctx.store.tl, "report_purge", None)
                self._json({"deleted": deleted, **({"report_aggregates_deleted": report} if report is not None else {})})
            else:
                self._json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            self._guard(lambda: self._json({"error": "not found"}, 404), (KeyError, TypeError, ValueError, OSError), path)

    return Handler


UNAVAILABLE_TEXT = "live source is unavailable; try again"


def serve(cfg: Config, store: Any) -> int:
    ctx = make_context(cfg, store)
    sys.setswitchinterval(cfg.switch_interval_s)
    httpd = make_server(("0.0.0.0", cfg.http_port), make_handler(ctx), cfg.http_backlog)

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, legacy_fallback=ctx.fallback)
    httpd.serve_forever()
    return 0
