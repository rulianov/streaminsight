"""HTTP API (every replica serves it; it is stateless and reads memory caches, PostgreSQL and the dependencies).

Legacy routes, same shapes, status codes and error texts as the monolith (app.py:123-127, 464-486): GET /api/health, /api/interfaces, /api/status and
DELETE /api/database. Additive /v1: health, health/nodes, health/events, health/settings, health/dead-letter, interfaces, status, maintenance/*.
Plus /healthz /readyz /metrics (this process) and /metrics/channels (2.6.0, the channels). The handler SUBCLASSES the unmodified streamscope ApiHandler (response framing: `_send`, `_query`, `_request_json`).

Partial answers (design 7.1): alarm-service down -> events without the merged alarms and `X-SI-Partial: alarm-service`; PostgreSQL down -> the latest
report and receivers from memory, `history: []`, `events: []`, `X-SI-Partial: health-db`; a stale sample is served as it is (the UI says "stale" after
15 s). `/api/health` never answers 5xx while a sample exists."""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import ThreadingHTTPServer
from typing import Any, Callable

import psycopg
from streamscope import channel_metrics
from streamscope.app import ApiHandler

from . import alarms as A
from . import httpc
from . import report as R
from .config import Config
from .kubecache import KubeCache
from .log import log
from .maintenance import Cleaner
from .metrics import Metrics
from .nodes import NodeCache, pod_accounting
from .selection import SourceFeed, channel, compose, with_content
from .storage import StorageView, build_spec
from .store import Busy, PgStore
from .telemetry_vendored import TelemetryLossTracker
from .tz import TimezoneProvider

SERVED_BY = "health-service"
MAX_BODY = 1 << 20
NO_STORE = {"Cache-Control": "no-store"}
UNAVAILABLE_TEXT = "live source is unavailable; try again"
SETTINGS_KEYS = {"event_subject", "rule_rmem_max_low", "rule_node_stale", "rule_source_unschedulable", "rule_service_crash"}
LABELS_OF_INTEREST = ("streaminsight.io/multicast", "streaminsight.io/listener", "streaminsight.io/if-media")


class Manager:
    settings = {"access_log": False}


class Context:
    def __init__(self, cfg: Config, store: PgStore, runtime: Any, metrics: Metrics, nodes: NodeCache, feed: SourceFeed, kcache: KubeCache,
                 alarm_source: A.AlarmSource, cleaner: Cleaner, tz: TimezoneProvider, pvc: Any, procinfo: Any,
                 analyses_running: Callable[[], int], clock: Callable[[], float] = time.time, ready: Callable[[], list[str]] | None = None,
                 planned: Callable[[str, float], dict[str, Any] | None] = lambda sid, now: None) -> None:
        self.cfg, self.store, self.runtime, self.metrics, self.nodes, self.feed, self.kcache = cfg, store, runtime, metrics, nodes, feed, kcache
        self.episodes = A.EpisodeSource(alarm_source)                  # 2.6.0: viewer episodes of /metrics/channels
        self.removed = A.RemovedSource(next((o.get("url", "") for o in getattr(cfg, "owners", ()) if o.get("name") == "metrics-service"), ""))
        self.alarms, self.cleaner, self.tz, self.pvc, self.procinfo, self.analyses_running, self.clock = alarm_source, cleaner, tz, pvc, procinfo, analyses_running, clock
        self.ready = ready or self._ready
        self.planned = planned                                         # 2.3.0: maintenance windows (a label on `channel`)
        self.started = clock()
        from .cachemgmt import CacheOrchestrator                       # cycle 24: /api/cache* over the cache owners
        self.cache = CacheOrchestrator(list(cfg.cache_owners), store, cfg.cache_timeout_s, cfg.cache_clean_timeout_s) \
            if cfg.cache_owners else None
        self.telemetry = TelemetryLossTracker(cfg.telemetry_recent_s)     # per replica, updated by every /api/health (design A.4)
        self.storage = StorageView(store, build_spec(cfg.storage), cfg.storage_interval_s, clock) if cfg.storage else None
        self.draining = threading.Event()             # SIGTERM: /readyz answers 503 and every response carries `Connection: close` (D-5, rolling updates)
        self._inflight = 0
        self._idle = threading.Condition()

    def request_started(self) -> None:
        with self._idle:
            self._inflight += 1

    def request_done(self) -> None:
        with self._idle:
            self._inflight -= 1
            if self._inflight <= 0:
                self._idle.notify_all()

    def wait_idle(self, timeout_s: float) -> bool:
        """Block until no request is being handled (True) or the timeout passes (False)."""
        with self._idle:
            return self._idle.wait_for(lambda: self._inflight <= 0, timeout_s)

    def _ready(self) -> list[str]:
        out = []
        if not self.kcache.synced():
            out.append("Kubernetes lists not synced")
        if not self.nodes.synced:
            out.append("NODE_STATE watch not started")
        return out

    # ------------------------------------------------------------------ node selection (design 7.1, Q6)
    def node_names(self) -> list[str]:
        return sorted({*self.nodes.nodes(), *(n["name"] for n in self.kcache.node_list())})

    def primary_node(self, requested: str | None = None) -> str | None:
        names = self.node_names()
        if requested:
            return requested if requested in names else None
        if self.cfg.primary_node:
            return self.cfg.primary_node
        ready_multicast = [n["name"] for n in self.kcache.node_list()
                           if n["ready"] and (n["labels"].get("streaminsight.io/multicast") == "true")]
        if ready_multicast:
            return ready_multicast[0]
        return names[0] if names else None

    # ------------------------------------------------------------------ pieces
    def rows(self, include_shadow: bool = False) -> list[dict[str, Any]]:
        return compose(self.kcache.cr_list(), self.feed, self.clock(), include_shadow)

    def tree(self, node: str, value: dict[str, Any]) -> dict[str, Any]:
        return pod_accounting(self.nodes.pods_for(node), self.kcache.pod_info(), self.cfg.app_namespaces, (value.get("cpu") or {}).get("cores") or 1)

    def latest(self, node: str | None) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
        """(legacy-shaped latest report, the raw node value, tree accounting). No sample yet: ({}, None, {}) as legacy before its first sample."""
        entry = self.nodes.get(node) if node else None
        if entry is None:
            return {}, None, {}
        tree = self.tree(node, entry.value)
        rep = R.build_report(entry.value, tree, list(self.pvc.values) if self.pvc is not None else [], self.procinfo.read(), self.cfg.product,
                             self.clock() - self.procinfo.started)
        return rep, entry.value, tree

    LITE_METRICS = ("pid_packets", "pes_timing", "error_pids")          # the monolith's MonitorManager.status(lite) (cycle 23 W4)
    LITE_STATE = ("pid_names",)

    def status(self, lite: bool = False) -> dict[str, Any]:
        """`MonitorManager.status(lite)` of the monolith (cycle 23 W4) over the composed rows: per input `telemetry_drops_recent` /
        `telemetry_drops_last_at` (this replica's tracker), `cc_errors_15m` / `sync_errors_15m` (ErrorWindows over the KV values this replica saw,
        left out like the monolith when there is no sample in the window); `lite` drops the per-PID detail and adds `metrics.pid_active`. Additive:
        `channel` (2.2.0, `selection.channel`; the receiver's `service` object is served as published) and `server_time_zone` (the zone the UI's "Server" display uses; the monolith sends it in /api/health)."""
        now = self.clock()
        rows = self.rows()
        self.telemetry.observe([row["public"] for row in rows if row["enabled"]], now)
        streams = []
        for row in rows:
            item = with_content(row["settings"], row["public"])
            if row.get("instance"):
                item["instance"] = row["instance"]  # 2.5.0: tells a deleted-and-re-added source from the one before (shares)
            item["channel"] = channel(row["kind"], item, now, self.planned(item["id"], now))
            item["telemetry_drops_recent"] = self.telemetry.recent(item["id"], now)
            item["telemetry_drops_last_at"] = self.telemetry.last_at(item["id"])
            window = self.feed.errors.window(row["name"], now) if item.get("status") != "disabled" else None
            if window is not None:
                item["cc_errors_15m"] = window["cc_errors"]
                item["sync_errors_15m"] = window["sync_errors"]
            if lite:
                metrics = item.get("metrics")
                if isinstance(metrics, dict):
                    packets = metrics.get("pid_packets") or {}
                    item["metrics"] = {k: v for k, v in metrics.items() if k not in self.LITE_METRICS}
                    item["metrics"]["pid_active"] = sum(1 for count in packets.values() if count)
                for key in self.LITE_STATE:
                    item.pop(key, None)
            streams.append(item)
        return {"streams": streams, "retention_days": self.cfg.retention_days, "server_time": now, "server_time_zone": self.tz.zone().key,
                "telemetry_window_s": self.telemetry.window_s, "error_window_s": self.feed.errors.window_s, "lite": lite}

    def receivers_inputs(self, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        now = self.clock()
        self.telemetry.observe([row["public"] for row in rows if row["enabled"]], now)
        recs = []
        for row in rows:
            if not row["enabled"]:
                continue
            item = row["public"]
            full = row["full"]
            restarts = int(item.get("receiver_restarts", 0) or 0) + int(row.get("container_restarts") or 0)
            age = (max(0.0, now - float(full["published_at"])) if row["kind"] == "probe" and full.get("published_at") else item.get("snapshot_age_s"))
            recs.extend(R.receivers([item], restarts=lambda _i, r=restarts: r, age=lambda _i, a=age: a, telemetry=self.telemetry, now=now))
        return recs, R.inputs([row["public"] for row in rows], now, self.analyses_running())


def make_handler(ctx: Context) -> type[ApiHandler]:
    class Handler(ApiHandler):
        server_version = "health-service"
        manager = Manager()

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            if ctx.draining.is_set():
                self.send_header("Connection", "close")               # keep-alive clients reconnect, to a pod that is not stopping
                self.close_connection = True
            super().end_headers()

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > MAX_BODY:
                self.close_connection = True
            data = ApiHandler._request_json(self)
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        def _jsonh(self, data: Any, status: int = 200, partial: list[str] | None = None) -> None:
            headers = dict(NO_STORE)
            if partial:
                headers["X-SI-Partial"] = ", ".join(partial)
            self._send(json.dumps(data, separators=(",", ":"), default=str).encode(), "application/json", status, headers)

        def _guard(self, fn: Callable[[], None], caught: tuple[type[BaseException], ...]) -> None:
            ctx.request_started()                                 # the drain on SIGTERM waits for the requests being handled
            try:
                self._guarded(fn, caught)
            finally:
                ctx.request_done()

        def _guarded(self, fn: Callable[[], None], caught: tuple[type[BaseException], ...]) -> None:
            started, self._status = time.time(), 0
            path = self.path.split("?", 1)[0]
            try:
                with ctx.store.api_scope():                       # request threads borrow from the bounded api pool and give the connection back
                    fn()
            except Busy as exc:
                self._json({"error": str(exc)}, 409)
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except psycopg.Error as exc:
                if type(exc).__name__ == "PoolTimeout":
                    ctx.metrics.inc("pg_pool_wait_timeouts_total")
                log("db.error", level="error", error=str(exc).strip()[:200])
                ctx.metrics.inc("health_api_db_errors_total")
                self._json({"error": "database unavailable"}, 503)
            if path not in ("/healthz", "/readyz", "/metrics"):
                ctx.metrics.inc("health_http_requests_total")
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        # ------------------------------------------------------------------ GET
        def do_GET(self) -> None:
            self._guard(self._get, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if path == "/healthz":
                problems = ctx.runtime.problems()
                self._json({"status": "ok" if not problems else "stalled", "problems": problems}, 200 if not problems else 503)
            elif path == "/readyz":
                problems = ctx.ready()                            # PostgreSQL is NOT a readiness condition: the legacy page must keep working without it
                if ctx.draining.is_set():
                    problems = [*problems, "draining"]
                self._json({"status": "ready" if not problems else "unavailable", "problems": problems}, 200 if not problems else 503)
            elif path == "/metrics":
                self._metrics()
            elif path == channel_metrics.PATH:
                self._channel_metrics()
            elif path == "/api/health":
                self._health(query, v1=False)
            elif path in ("/api/cache", "/api/cache/results", "/api/cache/pins"):
                self._cache_get(path, query)
            elif path == "/api/interfaces":
                node = ctx.primary_node()
                entry = ctx.nodes.get(node) if node else None
                self._jsonh(entry.value.get("ipv4", []) if entry else [])
            elif path == "/api/status":
                self._status_legacy(query)
            elif path == "/v1/health":
                self._health(query, v1=True)
            elif path == "/v1/health/nodes":
                self._jsonh({"items": self._nodes_summary()})
            elif path.startswith("/v1/health/nodes/"):
                self._node_detail(path.split("/", 4)[4])
            elif path == "/v1/health/events":
                self._events(query)
            elif path == "/v1/health/coverage":
                self._coverage(query)
            elif path == "/v1/health/settings":
                self._jsonh(self._settings())
            elif path == "/v1/health/dead-letter":
                self._jsonh({"items": ctx.store.dead_letters(min(int(query.get("limit", 100)), 1000)), "count": ctx.store.dead_letter_count()})
            elif path == "/v1/interfaces":
                self._interfaces(query.get("node"))
            elif path == "/v1/status":
                self._status_v1(query.get("include") == "shadow")
            elif path == "/v1/maintenance/runs":
                self._jsonh({"items": ctx.store.runs(min(int(query.get("limit", 50)), 500))})
            elif re.fullmatch(r"/v1/maintenance/runs/\d+", path):
                run = ctx.store.run(int(path.rsplit("/", 1)[1]))
                self._jsonh(run if run else {"error": "not found"}, 200 if run else 404)
            else:
                self.send_error(404)

        def _metrics(self) -> None:
            for name, s in ctx.store.pool_stats().items():
                ctx.metrics.set("pg_pool_in_use", s["in_use"], pool=name)
                ctx.metrics.set("pg_pool_size", s["size"], pool=name)
                ctx.metrics.set("pg_pool_max", s["max"], pool=name)
                ctx.metrics.set("pg_pool_waiting", s["waiting"], pool=name)
            now = ctx.clock()
            nodes = ctx.nodes.nodes()
            ctx.metrics.set("health_nodes", len(nodes))
            ctx.metrics.set("health_source_state_entries", ctx.feed.count())
            ctx.metrics.set("health_node_state_invalid_total", ctx.nodes.bad_total)
            ctx.metrics.clear("health_node_sample_age_seconds")
            for name, e in nodes.items():
                ctx.metrics.set("health_node_sample_age_seconds", now - e.received, node=name)
            try:
                oc = ctx.store.outbox_counts()
                ctx.metrics.set("health_outbox_pending", oc["pending"])
                ctx.metrics.set("health_dead_letter_rows", ctx.store.dead_letter_count())
            except psycopg.Error:
                pass                                              # the process metrics are still worth serving while the database is down
            self._send(ctx.metrics.render().encode(), "text/plain; version=0.0.4")

        def _channel_metrics(self) -> None:
            """2.6.0: the channel states of /api/status in the Prometheus text format (streamscope.channel_metrics)."""
            if not ctx.kcache.crs_at:
                self._jsonh({"error": UNAVAILABLE_TEXT}, 503)
                return
            items = ctx.status(lite=True)["streams"]
            rows = ctx.episodes.rows(channel_metrics.episode_query(ctx.clock()))
            episodes = None if rows is None else channel_metrics.count_rows(rows, ctx.removed.times())
            self._send(channel_metrics.render(items, episodes).encode(), channel_metrics.CONTENT_TYPE)

        # ------------------------------------------------------------------ health
        def _history_events(self, node: str, range_s: float, v1: bool) -> tuple[list, list, list[str]]:
            partial: list[str] = []
            since = ctx.clock() - range_s
            try:
                history = ctx.store.host_series(node, since, max(5.0, range_s / 360))
                if v1:
                    own = ctx.store.events(since, None, None, [node, "cluster"], None, 500)
                else:
                    own = ctx.store.node_events(node, since, 500)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:200])
                history, own = [], []
                partial.append("health-db")
            alarm_rows: list[dict[str, Any]] = []
            try:
                alarm_rows = ctx.alarms.events(since, 500)
            except httpc.Unavailable:
                partial.append("alarm-service")
            if v1:
                own = [{**e, "ts": e["ts"]} for e in own]
                alarm_rows = [{**a, "node": None, "origin": "alarm-service"} for a in alarm_rows]
            return history, A.merge(own, alarm_rows, 500), partial

        def _health(self, query: dict[str, str], v1: bool) -> None:
            range_s = R.clamp_range(query.get("range"))
            requested = query.get("node")
            node = ctx.primary_node(requested)
            if requested and node is None:
                raise ValueError(f"unknown node {requested!r}")
            latest, value, tree = ctx.latest(node)
            rows = ctx.rows()
            recs, inputs = ctx.receivers_inputs(rows)
            history, events, partial = self._history_events(node, range_s, v1) if node else ([], [], [])
            storage = ctx.storage.block() if ctx.storage is not None else None
            if storage is not None and latest and "error" not in latest:
                latest = {**latest, "storage": storage}
            # cycle 23 U4a: server_time_zone after the sampler report, before receivers (the monolith's MonitorManager.health order)
            body = {**latest, "history": history, "events": events, "range_s": range_s, "server_time_zone": ctx.tz.zone().key, "receivers": recs,
                    "telemetry_window_s": ctx.telemetry.window_s, "inputs": inputs}
            if ctx.cache is not None and not v1:
                body["cache"] = ctx.cache.health_block()          # cycle 24: the monolith's /api/health `cache` block
            if v1:
                body["node"] = node
                body["nodes"] = self._nodes_summary()
                body["receivers"] = R.v1_receivers(rows, tree.get("pods", {}), ctx.kcache.pod_info(), ctx.clock(), ctx.telemetry) if rows else []
            self._jsonh(body, 200, partial)

        def _nodes_summary(self) -> list[dict[str, Any]]:
            now = ctx.clock()
            samples = ctx.nodes.nodes()
            out = []
            for name in ctx.node_names():
                meta = next((n for n in ctx.kcache.node_list() if n["name"] == name), {})
                e = samples.get(name)
                v = e.value if e else {}
                out.append({"name": name, "ready": meta.get("ready"), "labels": {k: v2 for k, v2 in (meta.get("labels") or {}).items() if k in LABELS_OF_INTEREST},
                            "last_sample_age_s": round(now - e.received, 1) if e else None, "cpu_percent": (v.get("cpu") or {}).get("percent"),
                            "memory_percent": (v.get("memory") or {}).get("used_percent"), "rmem_max": (v.get("net_core") or {}).get("rmem_max"),
                            "agent": v.get("agent")})
            return out

        def _node_detail(self, name: str) -> None:
            e = ctx.nodes.get(name)
            if e is None:
                self._jsonh({"error": "unknown node"}, 404)
                return
            tree = ctx.tree(name, e.value)
            top = sorted(tree.get("pods", {}).values(), key=lambda p: (-p["cpu_cores"], -p["working_set_bytes"]))[:20]
            self._jsonh({"node": name, "sample": e.value, "sample_age_s": round(ctx.clock() - e.received, 1),
                         "tree": {k: v for k, v in tree.items() if k != "pods"}, "top_pods": top})

        def _events(self, query: dict[str, str]) -> None:
            limit = min(int(query.get("limit", 500)), 5000)
            if limit < 1:
                raise ValueError("limit must be positive")
            f = lambda k: float(query[k]) if query.get(k) else None            # noqa: E731
            self._jsonh({"items": ctx.store.events(f("since"), f("until"), query.get("severity"), query.get("node"), query.get("code"), limit)})

        def _coverage(self, query: dict[str, str]) -> None:
            """Cycle 22 (cluster-internal, read by report-service): events and host statistics of a report period."""
            try:
                start, end = float(query["from"]), float(query["to"])
            except (KeyError, ValueError):
                raise ValueError("from and to (epoch seconds) are required") from None
            if not (start == start and end == end) or start < 0 or end <= start or end - start > 403 * 86400:
                raise ValueError("choose a valid range of at most 400 days: from < to")
            self._jsonh({"from": start, "to": end, **ctx.store.coverage(start, end, query.get("node") or None)})

        def _interfaces(self, node: str | None) -> None:
            nodes = ctx.nodes.nodes()
            if node:
                if node not in nodes:
                    self._jsonh({"error": "unknown node"}, 404)
                    return
                self._jsonh({node: nodes[node].value.get("ipv4", [])})
            else:
                self._jsonh({n: e.value.get("ipv4", []) for n, e in sorted(nodes.items())})

        # ------------------------------------------------------------------ status
        def _status_legacy(self, query: dict[str, str]) -> None:
            if not ctx.kcache.crs_at:
                self._jsonh({"error": UNAVAILABLE_TEXT}, 503)
                return
            self._jsonh(ctx.status(query.get("lite") == "1"))

        def _status_v1(self, shadow: bool) -> None:
            if not ctx.kcache.crs_at:
                self._jsonh({"error": UNAVAILABLE_TEXT}, 503)
                return
            now = ctx.clock()
            items = [{**with_content(row["settings"], row["full"]), "phase": row["phase"], "reason": row["reason"], "cr_name": row["name"], "engine": row["engine"], "record": row["record"],
                      "kind": row["kind"], "channel": channel(row["kind"], with_content(row["settings"], row["full"]), now, ctx.planned(row["id"], now))}
                     for row in ctx.rows()]
            body: dict[str, Any] = {"items": items, "retention_days": ctx.cfg.retention_days}
            if shadow:
                body["shadow"] = [e for e in ctx.feed.state.values() if e.get("shadow")]
            self._jsonh(body)

        # ------------------------------------------------------------------ settings
        def _settings(self) -> dict[str, Any]:
            stored = ctx.store.settings()
            return {"event_subject": stored.get("event_subject", ctx.cfg.initial_event_subject),
                    "subject": ctx.runtime.event_subject(), "rules": dict(ctx.runtime.flags), "node_in_message": ctx.cfg.node_in_message,
                    "primary_node": ctx.cfg.primary_node or None, "timezone": {"effective": ctx.tz.zone().key, "source": ctx.tz.source},
                    "retention_days": ctx.cfg.retention_days}

        # ------------------------------------------------------------------ POST / DELETE
        def do_POST(self) -> None:
            self._guard(self._post, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _post(self) -> None:
            path, _ = self._query()
            if path == "/v1/health/settings":
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                data = self._request_json()
                unknown = set(data) - SETTINGS_KEYS
                if unknown:
                    raise ValueError(f"unknown setting(s) {sorted(unknown)}; send any of {sorted(SETTINGS_KEYS)}")
                if not data:
                    raise ValueError(f"nothing to change; send any of {sorted(SETTINGS_KEYS)}")
                if "event_subject" in data and data["event_subject"] not in ("shadow", "live"):
                    raise ValueError('event_subject must be "shadow" or "live"')
                for key, value in data.items():
                    if key != "event_subject" and type(value) is not bool:
                        raise ValueError(f"{key} must be true or false")
                for key, value in data.items():
                    ctx.store.set_setting(key, value, "api")
                    log("settings.changed", key=key, value=value)
                ctx.runtime.subject_cache = (0.0, ctx.runtime.subject_cache[1])
                ctx.runtime.flags_at = 0.0
                ctx.runtime.refresh_flags(ctx.clock())                 # the rule flags take effect at once on this replica, the leader re-reads them every 5 s
                self._jsonh(self._settings())
            elif path in ("/api/cache/plan", "/api/cache/clean", "/api/cache/pins", "/api/cache/results/clean"):
                self._cache_post(path, self._request_json())
            elif path == "/v1/maintenance/clean":
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send as application/json")
                status, body, run_id, owners = ctx.cleaner.clean(self._request_json())
                self._jsonh({**body, "run_id": run_id, "owners": owners}, status)
            else:
                self._json({"error": "not found"}, 404)

        # ------------------------------------------------------------------ cycle 24: media cache (Admin > Maintenance)
        def _cache_get(self, path: str, query: dict[str, str]) -> None:
            if ctx.cache is None:
                self._json({"available": False, "reason": "no cache owners configured (HS_CACHE_OWNERS)"})
            elif path == "/api/cache":
                self._json(ctx.cache.usage())
            elif path == "/api/cache/results":
                self._json(ctx.cache.results(query.get("any") == "1"))
            else:
                self._json({"path": query.get("path"), "pinned": False, "entries": 0})   # state is per owner; the toggle works

        def _cache_post(self, path: str, body: Any) -> None:
            if ctx.cache is None:
                self._json({"error": "no cache owners configured (HS_CACHE_OWNERS)"}, 501)
                return
            handler = {"/api/cache/plan": ctx.cache.plan, "/api/cache/clean": ctx.cache.clean, "/api/cache/pins": ctx.cache.pins,
                       "/api/cache/results/clean": ctx.cache.clean_results}[path]
            status, out = handler(body)
            self._json(out, status)

        def do_PUT(self) -> None:
            self._guard(self._put, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _put(self) -> None:
            path, _ = self._query()
            if path != "/api/cache/settings":
                self._json({"error": "not found"}, 404)
            elif ctx.cache is None:
                self._json({"error": "no cache owners configured (HS_CACHE_OWNERS)"}, 501)
            else:
                status, out = ctx.cache.settings(self._request_json())
                self._json(out, status)

        def do_DELETE(self) -> None:
            self._guard(self._delete, (KeyError, TypeError, ValueError, OSError))

        def _delete(self) -> None:
            if self.path.split("?", 1)[0] != "/api/database":
                self._json({"error": "not found"}, 404)
                return
            status, body, _run, _owners = ctx.cleaner.clean(self._request_json())
            self._jsonh(body, status)

    return Handler


def serve_http(port: int, ctx: Context) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), make_handler(ctx))
    httpd.daemon_threads = True
    return httpd
