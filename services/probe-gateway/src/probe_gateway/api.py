"""probe-gateway: HTTP to per-source command routing (design 1.2, 5).

For each request the source id selects the engine through the LiveSource informer:
  CR missing or engine=legacy -> reverse proxy to legacy-core, answer relayed verbatim (all sources in cycle 11)
  /bitrates /srt /series      -> reverse proxy to history.url (legacy-core now, metrics-service after cycle 9)
  engine=probe                -> NATS request-reply on si.v1.probe.cmd.<id>.<verb>, answers shaped exactly as legacy's handlers do
The handler SUBCLASSES the unmodified streamscope ApiHandler and reuses `_send`, `_json`, `_query` so the answers match byte for byte.
"""
from __future__ import annotations

import json
import re
import signal
import threading
import time
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

from streamscope import input_test
from streamscope.app import ApiHandler
from streamscope.capturegroup import NoSuchGroup

from . import natscmd
from .cache import SingleFlight
from .config import Config
from .crmap import engine_of
from .groups import GroupOps
from .informer import Informer, SourceCache
from .inputtests import ControllerTests
from .log import log
from .metrics import Metrics
from .natscmd import BusTimeout, BusUnavailable, NoResponders, Bus, Result
from .proxy import FORWARDED_REQUEST_HEADERS, HISTORY_REQUEST_HEADERS, Upstream, UpstreamUnavailable, relay

MAX_BODY = 1 << 20
MAX_FORWARD_BODY = 4 << 20
SERVED_BY = "probe-gateway"
CAPTURE_PATHS = ("/api/capture", "/api/capture/stop", "/api/capture/trigger")
HISTORY_SUFFIXES = ("/bitrates", "/srt", "/series")
DISABLED_THUMBNAIL = {"eligible": False, "reason": "Input is disabled"}
NOT_RUNNING = "input is not running"
STREAM_NOT_RUNNING = "stream is not running"
UPSTREAM_DOWN = "{} is unavailable; try again"
UNKNOWN_INPUT = "unknown input"            # legacy MonitorManager text (monitor.py:2429), HTTP 400 through ApiHandler
NOT_FOUND = "not found"                    # legacy ApiHandler text for unknown paths
# Capture files are named <source id>-<YYYYmmdd-HHMMSS>[+-hhmm]-<kind>.ts (monitor.py CAPTURE_NAME / capture_stamp). Names written
# before cycle 23 (U4d) carry no UTC offset; newer ones carry the server zone's offset, which may be +0000 or positive (+0530).
STAMP = re.compile(r"-\d{8}-\d{6}(?:[+-]\d{4})?-")


def owner_of(file_name: str, source_ids: list[str]) -> str | None:
    """The engine=probe source a capture file name belongs to: the longest id that is followed by -YYYYmmdd-HHMMSS[+-hhmm]- (ids may contain '-')."""
    best = None
    for source_id in source_ids:
        if file_name.startswith(source_id) and STAMP.match(file_name, len(source_id)) and (best is None or len(source_id) > len(best)):
            best = source_id
    return best


@dataclass
class Context:
    cfg: Config
    cache: SourceCache
    bus: Bus | None
    metrics: Metrics = field(default_factory=Metrics)
    informer: Informer | None = None

    def __post_init__(self) -> None:
        # legacyUrl="" is the legacy-free mode (cycle 16a): nothing is ever proxied to legacy-core.
        self.legacy = Upstream(self.cfg.legacy_url, "legacy-core") if self.cfg.legacy_url else None
        self.history = Upstream(self.cfg.history, "history") if self.cfg.history else None
        self.registry = Upstream(self.cfg.registry_url, "source-registry") if self.cfg.registry_url else None
        self.flights = SingleFlight(self.cfg.thumb_ttl_s)
        self.groups = GroupOps(lambda: self.bus, self.cache, self.cfg, self.metrics)
        self.tests = ControllerTests(self.cfg.source_controller_url)

    def ready(self) -> bool:
        return self.informer is None or self.informer.synced


def make_handler(ctx: Context) -> type[ApiHandler]:
    cfg, cache, metrics = ctx.cfg, ctx.cache, ctx.metrics

    class Handler(ApiHandler):
        server_version = "probe-gateway"
        manager = SimpleNamespace(settings={"access_log": False})
        _status = 0
        _upstream = "gateway"

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            self.send_header("X-SI-Pod", cfg.pod_name)
            self.send_header("X-SI-Upstream", self._upstream)
            super().end_headers()

        # ------------------------------------------------------------------ plumbing
        def _guard(self, fn: Any, caught: tuple[type[BaseException], ...]) -> None:
            started, self._status, self._upstream = time.time(), 0, "gateway"
            try:
                fn()
            except NoSuchGroup as exc:
                self._json({"error": str(exc)}, 404)
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except NoResponders:
                metrics.inc("gateway_nats_total", outcome="no_responders")
                self._json({"error": natscmd.NO_RESPONDERS_TEXT}, 400)
            except BusTimeout:
                metrics.inc("gateway_nats_total", outcome="timeout")
                self._json({"error": natscmd.TIMEOUT_TEXT}, 400)
            except BusUnavailable:
                metrics.inc("gateway_nats_total", outcome="bus_down")
                self._json({"error": natscmd.BUS_DOWN_TEXT}, 503)
            except UpstreamUnavailable as exc:
                log("upstream.unavailable", level="warning", upstream=self._upstream, error=str(exc)[:60])
                metrics.inc("gateway_upstream_errors_total", upstream=self._upstream)
                if self._status == 0:
                    self._json({"error": UPSTREAM_DOWN.format(self._upstream)}, 502)
            except Exception as exc:                     # noqa: BLE001
                log("http.crash", level="error", error=type(exc).__name__)
                if self._status == 0:
                    self._json({"error": "internal error"}, 500)
            path = self.path.split("?", 1)[0]
            if path not in ("/healthz", "/readyz", "/metrics"):
                log("http", method=self.command, path=_log_path(path), status=self._status, upstream=self._upstream,
                    ms=round((time.time() - started) * 1000, 1))

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY:
                self.close_connection = True
                raise ValueError("request body too large")
            return self.rfile.read(length)

        # ------------------------------------------------------------------ proxying
        def _proxy(self, upstream: Upstream, timeout: float, body: bytes | None = None,
                   allowed: tuple[str, ...] = FORWARDED_REQUEST_HEADERS) -> None:
            self._upstream = upstream.label
            metrics.inc("gateway_proxied_total", upstream=upstream.label)
            relay(self, upstream, self.path, body, timeout, allowed=allowed)

        def _unknown_input(self) -> None:
            self._json({"error": UNKNOWN_INPUT}, 400)

        def _to_legacy(self, timeout: float, body: bytes | None = None) -> None:
            """Hand the request to legacy-core; in legacy-free mode (legacyUrl="") a source legacy would have to run is unknown."""
            if ctx.legacy is None:
                self._unknown_input()
            else:
                self._proxy(ctx.legacy, timeout, body)

        def _proxy_generic(self) -> None:
            path = self.path.split("?", 1)[0]
            upstream = ctx.legacy
            if ctx.registry is not None and path.startswith("/api/streams") and self.command in ("POST", "DELETE", "PUT", "PATCH"):
                upstream = ctx.registry                    # route.methodSplit=false: the registry owns the writes
            if upstream is None:                           # legacy-free mode: an unknown path is a 404, never a proxy to an empty URL
                if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > MAX_FORWARD_BODY:
                        self.close_connection = True
                        raise ValueError("request body too large")
                    if length:
                        self.rfile.read(length)
                self._json({"error": NOT_FOUND}, 404)
                return
            body = None
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                length = int(self.headers.get("Content-Length", "0"))
                if length > MAX_FORWARD_BODY:
                    self.close_connection = True
                    raise ValueError("request body too large")
                body = self.rfile.read(length) if length else None
            self._proxy(upstream, cfg.proxy_timeout_s, body)

        def _engine(self, source_id: str) -> tuple[str, dict[str, Any] | None]:
            obj = cache.by_source_id(source_id)
            if obj is None:
                return "legacy", None
            return engine_of(obj), obj

        def _bus(self, source_id: str, verb: str, args: dict[str, Any] | None = None) -> Result:
            if ctx.bus is None:
                raise BusUnavailable()
            if not natscmd.valid_subject_token(source_id):
                raise NoResponders()
            self._upstream = "probe"
            metrics.inc("gateway_nats_requests_total", verb=verb)
            result = natscmd.call(ctx.bus, source_id, verb, args)
            metrics.inc("gateway_nats_total", outcome="ok" if result.ok else "probe_error")
            return result

        def _answer(self, result: Result, status: int = 200, wrap: str | None = None) -> None:
            """A probe's reply as the legacy handler would have answered."""
            if not result.ok:
                self._json({"error": result.error}, result.status)
            else:
                self._json({wrap: result.result} if wrap else result.result, status)

        # ------------------------------------------------------------------ input test (2.3.0)
        def _input_test(self, method: str, path: str) -> bool:
            """Checked here with the rules of a saved input (same texts as the single application), run by source-controller."""
            return input_test.serve(self, ctx.tests.start, ctx.tests.get, method, path)

        # ------------------------------------------------------------------ GET / HEAD
        def do_GET(self) -> None:
            self._guard(self._get, (KeyError, ValueError, OSError, json.JSONDecodeError, StopIteration))

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if self._input_test("GET", path):
                return
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                self._json({"status": "ready"} if ctx.ready() else {"status": "unavailable"}, 200 if ctx.ready() else 503)
            elif path == "/metrics":
                metrics.set("gateway_sources", len(cache))
                self._send(metrics.render().encode(), "text/plain; version=0.0.4", 200, {"Cache-Control": "no-store"})
            elif path == "/v1/in-use":
                self._in_use(query)
            elif path == "/api/capture/capabilities":
                self._json(ctx.groups.capabilities())
            elif path.startswith("/api/streams/") and path.endswith("/thumbnail"):
                self._thumbnail(path.split("/")[3])
            elif path.startswith("/api/streams/") and path.endswith("/pidstats"):
                self._pidstats(path.split("/")[3], query)
            elif path.startswith("/api/streams/") and path.endswith(HISTORY_SUFFIXES) and ctx.history is not None:
                self._proxy(ctx.history, cfg.history_timeout_s, allowed=HISTORY_REQUEST_HEADERS)
            elif ctx.legacy is None:
                self._json({"error": NOT_FOUND}, 404)
            else:
                self._proxy(ctx.legacy, cfg.fast_timeout_s)

        def _in_use(self, query: dict[str, str]) -> None:
            """The in-use checker of media-catalog (contract api/openapi.yaml): is a capture file being written by a probe?"""
            path = query.get("path") or ""
            if not path:
                self._json({"error": "path is required"}, 400)
                return
            source_id = owner_of(path.rsplit("/", 1)[-1], cache.source_ids("probe"))
            if source_id is None:
                self._json({"in_use": False, "reason": ""})
                return
            try:
                result = self._bus(source_id, "in_use", {"path": path})
            except NoResponders:
                self._json({"in_use": False, "reason": ""})                       # no running probe can be writing it
                return
            except BusTimeout:
                metrics.inc("gateway_nats_total", outcome="timeout")
                self._json({"error": natscmd.BUS_DOWN_TEXT}, 503)                 # media-catalog answers 503 "<host> is unavailable"
                return
            if not result.ok:
                self._json({"error": result.error}, 503 if result.status >= 500 else result.status)
            else:
                doc = result.result if isinstance(result.result, dict) else {}
                self._json({"in_use": bool(doc.get("in_use")), "reason": str(doc.get("reason") or "")})

        def _thumbnail(self, source_id: str) -> None:
            engine, obj = self._engine(source_id)
            if engine != "probe" or obj is None:
                self._to_legacy(cfg.fast_timeout_s)
                return
            if not (obj.get("spec") or {}).get("enabled", True):
                self._json(DISABLED_THUMBNAIL)
                return
            result = ctx.flights.do(source_id, lambda: self._bus(source_id, "thumbnail"))
            self._upstream = "probe"
            if result.binary:
                headers = {"Cache-Control": "no-store", **result.headers}
                self._send(result.body, result.content_type, result.status, headers)
            elif not result.ok:
                self._json({"error": result.error}, result.status)
            else:
                profile = result.result or {}
                self._json(profile, 200 if not profile.get("eligible") else 202)

        def _pidstats(self, source_id: str, query: dict[str, str]) -> None:
            engine, obj = self._engine(source_id)
            if engine != "probe" or obj is None:
                self._to_legacy(cfg.fast_timeout_s)
                return
            seconds = max(10, min(int(query.get("seconds", 900)), 3600))
            if not (obj.get("spec") or {}).get("enabled", True):
                raise ValueError(NOT_RUNNING)
            self._answer(self._bus(source_id, "pidstats", {"seconds": seconds}))

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            self._guard(self._post, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _post(self) -> None:
            path, _ = self._query()
            if self._input_test("POST", path):
                return
            if path in CAPTURE_PATHS:
                self._capture(path)
            elif path.startswith("/v1/probe/"):
                self._v1_probe(path)
            else:
                self._proxy_generic()

        def _capture_target(self, raw: bytes) -> tuple[dict[str, Any], dict[str, Any]] | None:
            """(data, cr) when this request is for an engine=probe source, else None (the request goes to legacy-core as it came)."""
            data = json.loads(raw or b"{}")
            source_id = data.get("stream_id") if isinstance(data, dict) else None
            if not isinstance(source_id, str):
                return None
            engine, obj = self._engine(source_id)
            return (data, obj) if engine == "probe" and obj is not None else None

        def _capture(self, path: str) -> None:
            raw = self._body()
            if path == "/api/capture/stop" and self._group_id(raw):              # cycle 30: stop every member of a group, by id
                self._json(ctx.groups.stop(self._group_id(raw)))
                return
            target = self._capture_target(raw)
            if target is None:
                self._to_legacy(cfg.proxy_timeout_s, raw)
                return
            data, obj = target
            if data.get("companions"):                                           # cycle 30: group capture; the planner checks every member
                self._group_capture(path, data)
                return
            source_id = data["stream_id"]
            if not (obj.get("spec") or {}).get("enabled", True):
                raise ValueError(STREAM_NOT_RUNNING)
            if path == "/api/capture":
                if data.get("mode", "buffer") == "record":
                    duration = data.get("duration_s")
                    args = {"duration_s": float(duration) if duration else None, "include_buffer": bool(data.get("include_buffer", False)),
                            "analyze": bool(data.get("analyze", True)), "meta": data.get("meta")}
                    self._answer(self._bus(source_id, "record_start", args), 202)
                else:
                    self._answer(self._bus(source_id, "capture", {"meta": data.get("meta"), "analyze": bool(data.get("analyze", True))}), 201)
            elif path == "/api/capture/stop":
                self._answer(self._bus(source_id, "record_stop"))
            else:
                self._answer(self._bus(source_id, "trigger_arm", {"spec": data}), 201)

        @staticmethod
        def _group_id(raw: bytes) -> Any:
            data = json.loads(raw or b"{}")
            return data.get("group_id") if isinstance(data, dict) else None

        def _group_capture(self, path: str, data: dict[str, Any]) -> None:
            """The GroupApiHandler's branches (monolith app.py): POST /api/capture (record 202 / buffer 201) and /trigger (201) with companions."""
            if path == "/api/capture":
                if data.get("mode", "buffer") == "record":
                    self._json(ctx.groups.start(data), 202)
                else:
                    self._json(ctx.groups.buffer(data), 201)
            elif path == "/api/capture/trigger":
                self._json(ctx.groups.arm(data), 201)
            else:                                                                # /stop with companions but no group_id: the single stop
                self._answer(self._bus(data["stream_id"], "record_stop"))

        def _v1_probe(self, path: str) -> None:
            parts = path.split("/")
            if len(parts) != 5 or parts[4] not in natscmd.VERBS:
                self._json({"error": "unknown probe command"}, 404)
                return
            source_id, verb = parts[3], parts[4]
            args = self._parse_args()
            engine, obj = self._engine(source_id)
            if obj is None:
                self._json({"error": "unknown input"}, 404)
            elif engine == "legacy":
                self._json({"error": "source is run by legacy-core"}, 409)
            elif not (obj.get("spec") or {}).get("enabled", True) and verb not in ("clear_history", "in_use"):
                raise ValueError(NOT_RUNNING)
            else:
                self._answer(self._bus(source_id, verb, args))

        def _parse_args(self) -> dict[str, Any]:
            data = json.loads(self._body() or b"{}")
            if not isinstance(data, dict):
                raise ValueError("send the command arguments as a JSON object")
            args = data.get("args", data)
            if not isinstance(args, dict):
                raise ValueError("args must be a JSON object")
            return args

        # ------------------------------------------------------------------ DELETE and everything else
        def do_DELETE(self) -> None:
            self._guard(self._delete, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _delete(self) -> None:
            if self.path.split("?", 1)[0] == "/api/capture/trigger":
                raw = self._body()
                if self._group_id(raw):                                          # cycle 30: disarm every member of a group, by id
                    self._json(ctx.groups.disarm(self._group_id(raw)))
                    return
                target = self._capture_target(raw)
                if target is not None:
                    data, obj = target
                    if not (obj.get("spec") or {}).get("enabled", True):
                        raise ValueError(STREAM_NOT_RUNNING)
                    self._answer(self._bus(data["stream_id"], "trigger_disarm"), wrap="trigger")
                else:
                    self._to_legacy(cfg.proxy_timeout_s, raw)
            else:
                self._proxy_generic()

        def _other(self) -> None:
            self._guard(self._proxy_generic, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        do_PUT = do_PATCH = do_OPTIONS = _other

    return Handler


def _log_path(path: str) -> str:
    return re.sub(r"^(/api/streams/)[^/]+", r"\1{id}", path)


def serve(cfg: Config, ctx: Context) -> int:
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(ctx))
    httpd.daemon_threads = True

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    log("api.listening", port=cfg.http_port, version=cfg.version)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        if ctx.informer:
            ctx.informer.stop()
    return 0
