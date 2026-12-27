"""HTTP API (every replica serves it; it is stateless and reads PostgreSQL and the Secret).

Legacy routes, same shapes, status codes and error texts as the monolith (app.py:133, 365-373): GET /api/notifications, POST /api/notifications,
POST /api/notifications/test (JSON-only guard: `send settings as application/json`, 400). Additive /v1/notifications/*: status, deliveries,
deliveries/{id}/retry, inputs. 2.3.0: /api/mutes (streamscope.mutes, the store is PostgreSQL). 2.6.0: /api/webhooks (streamscope.webhooks; PostgreSQL
plus the Secret). 2.7.0: /api/incident-messages (streamscope.incident_messages; PostgreSQL). Plus /healthz /readyz /metrics. The handler SUBCLASSES the unmodified streamscope ApiHandler (response framing:
`_json`, `_send`, `_query`, `_request_json`)."""
from __future__ import annotations

import json
import re
import time
from http.server import ThreadingHTTPServer
from typing import Any, Callable

import psycopg
from streamscope import incident_messages, mutes, webhooks
from streamscope.app import ApiHandler

from . import delivery as dv
from .kube import KubeError
from .log import log
from .metrics import Metrics
from .service import DependencyError, SettingsService
from .store import PgStore
from . import webhook_send
from .webhook_store import PgWebhooks

SERVED_BY = "notification-service"
MAX_BODY = 1 << 20
DELIVER_MAX_BODY = 6 << 20                                 # cycle 22: report mail with base64 attachments (design 5.3: 5 MB + JSON)


class Manager:
    settings = {"access_log": False}


class Context:
    def __init__(self, svc: SettingsService, store: PgStore, metrics: Metrics, health: Callable[[], list[str]], clock: Callable[[], float] = time.time,
                 known: Callable[[str], bool] = lambda stream_id: True, transport: Callable[..., str] | None = None) -> None:
        self.svc, self.store, self.metrics, self.health, self.clock = svc, store, metrics, health, clock
        self.known = known
        self.hooks = PgWebhooks(store, svc.secrets, clock)
        self.transport = transport or webhook_send.from_config(getattr(svc, "cfg", None))


def make_handler(ctx: Context) -> type[ApiHandler]:
    class Handler(ApiHandler):
        server_version = "notification-service"
        manager = Manager()

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            super().end_headers()

        def _deliver_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length > DELIVER_MAX_BODY:
                self.close_connection = True
                raise ValueError(f"request body exceeds {DELIVER_MAX_BODY // (1 << 20)} MB")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True
            data = ApiHandler._request_json(self)
            if not isinstance(data, dict):                         # the monolith drops the connection (AttributeError on a list); a clear 400 is kinder
                raise ValueError("body must be a JSON object")
            return data

        def _guard(self, fn: Callable[[], None], caught: tuple[type[BaseException], ...]) -> None:
            started, self._status = time.time(), 0
            path = self.path.split("?", 1)[0]
            try:
                with ctx.store.api_scope():                       # request threads borrow from the bounded api pool and give the connection back
                    fn()
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except DependencyError as exc:
                self._json({"error": str(exc)}, 503)
            except psycopg.Error as exc:
                if type(exc).__name__ == "PoolTimeout":
                    ctx.metrics.inc("pg_pool_wait_timeouts_total")
                log("db.error", level="error", error=str(exc).strip()[:200])
                ctx.metrics.inc("notify_api_db_errors_total")
                self._json({"error": "database unavailable"}, 503)
            if path not in ("/healthz", "/readyz", "/metrics"):
                ctx.metrics.inc("notify_http_requests_total")
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        # ------------------------------------------------------------------ GET
        def do_GET(self) -> None:
            self._guard(self._get, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        do_HEAD = do_GET

        def _get(self) -> None:
            if self._mutes("GET") or self._webhooks("GET") or self._incident_messages("GET"):
                return
            path, query = self._query()
            if path == "/healthz":
                problems = ctx.health()
                self._json({"status": "ok" if not problems else "stalled", "problems": problems}, 200 if not problems else 503)
            elif path == "/readyz":
                try:
                    ctx.store.ping()
                except psycopg.Error as exc:
                    self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
                else:
                    self._json({"status": "ready"})
            elif path == "/metrics":
                for name, s in ctx.store.pool_stats().items():
                    ctx.metrics.set("pg_pool_in_use", s["in_use"], pool=name)
                    ctx.metrics.set("pg_pool_size", s["size"], pool=name)
                    ctx.metrics.set("pg_pool_max", s["max"], pool=name)
                    ctx.metrics.set("pg_pool_waiting", s["waiting"], pool=name)
                try:
                    dv.refresh_metrics(ctx.store, ctx.store.get_settings()["cfg"], ctx.metrics, ctx.clock())
                except psycopg.Error:
                    pass                                          # the process metrics are still worth serving while the database is down
                self._send(ctx.metrics.render().encode(), "text/plain; version=0.0.4")
            elif path == "/api/notifications":
                self._json(ctx.svc.public())
            elif path == "/v1/notifications/settings":
                self._json({"timezone": ctx.svc.timezone_info(), "delivery": ctx.svc.delivery_status(), **ctx.svc.report_context()})
            elif path == "/v1/notifications/dead-letter":
                limit = min(int(query.get("limit", 100)), 1000)
                if limit < 1:
                    raise ValueError("limit must be positive")
                self._json(ctx.svc.dead_letter(query.get("channel") or None, int(query["after"]) if query.get("after") else None, limit))
            elif path == "/v1/notifications/status":
                self._status_doc()
            elif path == "/v1/notifications/deliveries":
                state = query.get("state")
                if state not in (None, "", "queued", "sending", "sent", "failed", "dead"):
                    raise ValueError("state must be queued, sending, sent, failed or dead")
                limit = min(int(query.get("limit", 100)), 1000)
                if limit < 1:
                    raise ValueError("limit must be positive")
                items = ctx.store.deliveries(state or None, query.get("channel") or None, int(query["after"]) if query.get("after") else None, limit)
                self._json({"items": items, "next_after": items[-1]["id"] if len(items) == limit else None})
            elif path == "/v1/notifications/inputs":
                self._json({"items": ctx.store.input_rows()})
            else:
                self.send_error(404)

        def _mutes(self, method: str) -> bool:
            path, _ = self._query()
            return mutes.serve(self, ctx.store, ctx.known, method, path, ctx.clock)

        def _webhooks(self, method: str) -> bool:
            path, _ = self._query()
            if not webhooks.is_path(path):
                return False
            try:
                return webhooks.serve(self, ctx.hooks, ctx.known, method, path, ctx.clock, ctx.transport)
            except KubeError as exc:
                log("secret.webhooks_failed", level="error", status=exc.status)
                raise DependencyError("webhook secret unavailable") from None

        def _incident_messages(self, method: str) -> bool:
            path, _ = self._query()
            return incident_messages.serve(
                self, ctx.store, lambda: {r["id"] for r in ctx.store.get_settings()["cfg"].get("rules", [])},
                lambda: {r[0] for r in ctx.store.q("SELECT id FROM webhooks")}, method, path)

        def _status_doc(self) -> None:
            leader = ctx.store.leader_info()
            delivery = ctx.svc.delivery_status()
            stored = ctx.store.get_status()
            doc, updated = stored if stored else ({}, 0.0)
            self._json({"leader": leader["holder"], "epoch": leader["epoch"], "since": leader["since"],
                        "lag": doc.get("lag", {}), "feeds": doc.get("feeds", {}), "nats": doc.get("nats"),
                        "outbox": ctx.store.outbox_counts(), "timezone": ctx.svc.timezone_info(), "delivery": delivery, "status": delivery["state"],
                        "status_message": delivery["message"], "status_age_s": round(ctx.clock() - updated, 1) if updated else None})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            self._guard(self._post, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _post(self) -> None:
            if self._mutes("POST") or self._webhooks("POST"):
                return
            path, _ = self._query()
            if path in ("/api/notifications", "/api/notifications/test", "/api/notifications/preview"):
                data = self._request_json()
                # JSON-only forces a CORS preflight, so other sites cannot change destinations (app.py:367).
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send settings as application/json")
                if path.endswith("/test"):
                    self._json(ctx.svc.test({**(data.get("channel") or {}), "test_to": data.get("test_to", "")}))
                elif path.endswith("/preview"):
                    self._json(ctx.svc.preview(data))
                else:
                    self._json(ctx.svc.save(data.get("settings") or {}, data.get("revision")))
            elif path == "/v1/notifications/settings":
                data = self._request_json()
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                unknown = set(data) - {"timezone"}
                if unknown or "timezone" not in data:
                    raise ValueError("send {\"timezone\": \"utc\" | \"server\" | \"zone:<IANA name>\"}")
                value = data["timezone"]
                if isinstance(value, dict):
                    value = value.get("mode")
                self._json({"timezone": ctx.svc.set_timezone(value)})
            elif path == "/v1/notifications/deliver":
                # cycle 22: report-service only (cluster-internal Service; the NetworkPolicy admits report-service, the Gateway route never
                # carries /v1/notifications/deliver). The body (attachments in base64) may be up to DELIVER_MAX_BODY.
                if self.headers.get("X-Forwarded-For") or self.headers.get("Forwarded"):
                    self._json({"error": "deliver is cluster-internal"}, 403)       # came through the Gateway (Traefik adds X-Forwarded-For)
                    return
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                self._json(ctx.svc.deliver(self._deliver_body()))
            elif path == "/v1/notifications/dead-letter/retry-all":
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                channel = self._request_json().get("channel") or None
                n = ctx.store.retry_all(channel)
                ctx.metrics.inc("notify_manual_retries_total", n)
                log("dead_letter.retry_all", count=n, channel=channel)
                self._json({"queued": n}, 202)
            elif re.fullmatch(r"/v1/notifications/dead-letter/\d+/retry", path):
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                did = int(path.split("/")[4])
                if not ctx.store.retry_delivery(did):
                    self._json({"error": "only a dead or failed delivery can be retried"}, 409)
                else:
                    ctx.metrics.inc("notify_manual_retries_total")
                    self._json({"queued": did}, 202)
            elif re.fullmatch(r"/v1/notifications/deliveries/\d+/retry", path):
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                did = int(path.split("/")[4])
                if not ctx.store.retry_delivery(did):
                    self._json({"error": "only a dead or failed delivery can be retried"}, 409)
                else:
                    ctx.metrics.inc("notify_manual_retries_total")
                    self._json({"queued": did}, 202)
            else:
                self._json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            self._guard(self._delete, (KeyError, TypeError, ValueError, OSError))

        def do_PUT(self) -> None:
            self._guard(self._put, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _put(self) -> None:
            if not (self._webhooks("PUT") or self._incident_messages("PUT")):
                self.close_connection = True
                self._json({"error": "not found"}, 404)

        def _delete(self) -> None:
            if not (self._mutes("DELETE") or self._webhooks("DELETE")):
                self._json({"error": "not found"}, 404)

    return Handler


def serve_http(port: int, ctx: Context) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), make_handler(ctx))
    httpd.daemon_threads = True
    return httpd
