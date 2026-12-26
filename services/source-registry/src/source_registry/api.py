"""source-registry API: the input CRUD, import/export and history-delete fan-out of the monolith (app.py), plus the additive /v1/sources
the channel settings (/api/channel-settings/{id}[/expected], both modes; settings.py)
and the channel profiles (/api/channel-profiles[/{id}], both modes; streamscope/profiles.py).

The handler SUBCLASSES the unmodified streamscope `ApiHandler` and reuses `_send`, `_json`, `_query`, `_static` unchanged. Branches are
copied from do_GET/do_POST/do_DELETE (line references in docs/design/cycle11-source-registry.md section 1).

mirror mode (default): every mutation is forwarded verbatim to legacy-core and legacy's answer is returned; the follower projects
legacy's file into the CRs. The registry never writes a CR here. The unmodified legacy methods also run on a per-request
RegistryManager (the shadow) and are compared with legacy's answer.
primary mode: the CRs are the store; the same unmodified methods produce the answer and CrWriter persists the diff.
"""
from __future__ import annotations

import json
import re
import signal
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Iterator
from urllib.parse import unquote

from streamscope import channel_settings, expected_content, profiles, spreadsheets
from streamscope.app import ApiHandler

from . import fanout, removed, shadow
from .config import Config
from .crmap import saved
from .informer import Informer, SourceCache
from .k8s import Kube, KubeError
from .log import log
from .manager import RegistryManager
from .metrics import Metrics
from .mirror import READ_TIMEOUT_APPLY_S, READ_TIMEOUT_S, LegacyClient, LegacyUnavailable, public_expected, wait_for_projection
from .settings import AnnotationSettings
from .writer import CrWriter, LeaseBusy, WriterLease

MAX_BODY = 1 << 20
MAX_FORWARD_BODY = 4 << 20
SERVED_BY = "source-registry"
STALE_TEXT = "input settings changed; preview the spreadsheet again"
ENABLED_RE = re.compile(r"/api/streams/[A-Za-z0-9_-]+/enabled")
UNAVAILABLE = {"error": "legacy-core is unavailable; try again"}


class FollowerState:
    """The follower's Lease annotations (heartbeat, last sync, errors), cached for 2 s."""

    def __init__(self, kube: Kube | None, cfg: Config, clock: Any = time.time) -> None:
        self.kube, self.cfg, self.clock = kube, cfg, clock
        self._at = 0.0
        self._value: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def get(self) -> dict[str, Any]:
        with self._lock:
            if self._value is not None and self.clock() - self._at < 2.0:
                return self._value
        value: dict[str, Any] = {"heartbeat_age_s": None, "last_sync": None, "sources": 0, "secrets": 0, "errors": [],
                                 "blocked_deletes": 0}
        try:
            lease = self.kube.get_lease(self.cfg.namespace, self.cfg.follower_lease) if self.kube else None
        except KubeError:
            lease = None
        if lease:
            ann = (lease.get("metadata") or {}).get("annotations") or {}
            beat = ann.get("streaminsight.io/heartbeat-unix")
            if beat:
                value["heartbeat_age_s"] = round(max(self.clock() - float(beat), 0.0), 1)
            value["last_sync"] = float(ann.get("streaminsight.io/last-sync-unix", 0) or 0) or None
            value["sources"] = int(ann.get("streaminsight.io/sources", 0) or 0)
            value["secrets"] = int(ann.get("streaminsight.io/secrets", 0) or 0)
            value["blocked_deletes"] = int(ann.get("streaminsight.io/blocked-deletes", 0) or 0)
            try:
                value["errors"] = json.loads(ann.get("streaminsight.io/errors", "[]"))
            except ValueError:
                value["errors"] = []
        with self._lock:
            self._value, self._at = value, self.clock()
        return value

    def stale(self) -> bool:
        age = self.get()["heartbeat_age_s"]
        return age is None or age > self.cfg.follower_stale_s

NOT_IN_EFFECT = "the saved settings are not in effect yet"   # written by source-controller into status.reason


@dataclass
class Context:
    cfg: Config
    cache: SourceCache
    legacy: LegacyClient
    metrics: Metrics = field(default_factory=Metrics)
    informer: Informer | None = None
    kube: Kube | None = None
    writer: CrWriter | None = None
    follower: FollowerState | None = None
    owner_client: Any = None
    write_lock: Any = field(default_factory=threading.Lock)   # one primary write at a time in this process (see session)
    write_wait_s: float = 20.0

    def __post_init__(self) -> None:
        if self.follower is None:
            self.follower = FollowerState(self.kube, self.cfg)
        self.metrics.describe("registry_shadow_mismatch_total", "Forwarded requests whose legacy answer differs from the shadow run")

    @property
    def primary(self) -> bool:
        return self.cfg.mode == "primary"

    def ready(self) -> bool:
        if self.informer is None:
            return True
        return self.informer.synced and (not self.primary or not self.informer.last_error)

    @contextmanager
    def session(self) -> Iterator[RegistryManager]:
        """Primary mode: local lock, writer Lease, fresh list, journal recovery, then a manager over the cache.

        The Lease is held in the pod's name, so it only excludes other pods; requests of this process are excluded by `write_lock`.
        Without it, a write planned from an older list deletes the source another request added in between."""
        assert self.kube is not None and self.writer is not None
        if not self.write_lock.acquire(timeout=self.write_wait_s):
            raise LeaseBusy("another request is writing the sources")
        try:
            with WriterLease(self.kube, self.cfg.namespace, self.cfg.writer_lease, self.cfg.pod_name):
                if self.informer is not None:
                    self.informer.refresh()
                self.writer.recover()
                yield RegistryManager.from_cache(self.cache, self.writer)
        finally:
            self.write_lock.release()

    def primary_import(self, rows: list[dict[str, Any]], apply: bool = False, revision: str | None = None) -> dict[str, Any]:
        """import_streams on the CRs. The unmodified legacy method hashes the stored dicts, which here hold a placeholder instead of
        passphrases, so the revision the client sees is ours (CR resourceVersions) and the method's own is only passed through."""
        if not apply:
            result = RegistryManager.from_cache(self.cache).import_streams(rows)
            result["revision"] = self.revision()
            return result
        with self.session() as mgr:
            before = self.revision()
            if revision != before:
                raise ValueError(STALE_TEXT)
            internal = mgr.import_streams(rows)["revision"]
            result = mgr.import_streams(rows, True, internal)
            result["revision"] = before
            return result

    def revision(self) -> str:
        """Primary-mode revision: sha256 over [(sourceId, resourceVersion)] in position order (no passphrase hash, design 3.4)."""
        import hashlib
        pairs = [((o.get("spec") or {}).get("sourceId"), o["metadata"].get("resourceVersion")) for o in self.cache.objects()]
        return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()


def make_handler(ctx: Context) -> type[ApiHandler]:
    cfg, cache, legacy, metrics = ctx.cfg, ctx.cache, ctx.legacy, ctx.metrics
    settings_store = AnnotationSettings(ctx.kube, cfg.namespace, cache)

    class Handler(ApiHandler):
        server_version = "source-registry"
        manager = SimpleNamespace(settings={"access_log": False})
        _status = 0
        _mirror: str | None = None

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            super().send_response(code, message)

        def end_headers(self) -> None:
            self.send_header("X-Served-By", SERVED_BY)
            self.send_header("X-SI-Pod", cfg.pod_name)
            if self._mirror and cfg.mode == "mirror":
                self.send_header("X-SI-Mirror", self._mirror)
            super().end_headers()

        # ------------------------------------------------------------------ plumbing
        def _guard(self, fn: Any, caught: tuple[type[BaseException], ...]) -> None:
            started, self._status, self._mirror = time.time(), 0, None
            try:
                fn()
            except caught as exc:
                self._json({"error": str(exc)}, 400)
            except LegacyUnavailable as exc:
                log("legacy.unavailable", level="warning", error=str(exc)[:80])
                self._json(UNAVAILABLE, 503)
            except LeaseBusy:
                self._json({"error": "another change is in progress; try again"}, 503)
            except KubeError as exc:
                log("kube.error", level="error", status=exc.status)
                self._json({"error": "input registry is unavailable; try again"}, 503)
            except Exception as exc:                          # noqa: BLE001  (legacy would drop the connection; we answer)
                log("http.crash", level="error", error=type(exc).__name__)
                self._json({"error": "internal error"}, 500)
            path = self.path.split("?", 1)[0]
            if path not in ("/healthz", "/readyz", "/metrics"):
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY:
                self.close_connection = True              # the body is not read; do not reuse the connection
                raise ValueError("request body too large")
            return self.rfile.read(length)

        @staticmethod
        def _parse(raw: bytes) -> Any:
            return json.loads(raw or b"{}")

        def _relay(self, status: int, headers: dict[str, str], body: bytes) -> None:
            """Pass legacy's answer through unchanged (status, Content-Type, Cache-Control, Content-Disposition, size)."""
            self.send_response(status)
            self.send_header("Content-Type", headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", headers["Content-Length"] if self.command == "HEAD" and "Content-Length" in headers
                             else str(len(body)))
            for name, value in headers.items():
                if name not in ("Content-Type", "Content-Length"):
                    self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _forward(self, body: bytes | None = None, method: str | None = None, target: str | None = None,
                     timeout: float = READ_TIMEOUT_S) -> tuple[int, dict[str, str], bytes]:
            return legacy.request(method or self.command, target or self.path, body, self.headers.get("Content-Type"), timeout)

        def _forward_relay(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_FORWARD_BODY:
                self.close_connection = True
                raise ValueError("request body too large")
            body = self.rfile.read(length) if self.command in ("POST", "PUT", "DELETE") else None
            self._relay(*self._forward(body))

        @staticmethod
        def _json_of(payload: bytes) -> Any:
            try:
                return json.loads(payload)
            except ValueError:
                return None

        def _v1_status(self, status: int, body: Any) -> int:
            return 409 if status == 400 and isinstance(body, dict) and body.get("error") == STALE_TEXT else status

        def _wait(self, expected: dict[str, dict[str, Any] | None]) -> None:
            ok = wait_for_projection(cache, expected, cfg.mirror_wait_s)
            self._mirror = "synced" if ok else "pending"
            if not ok:
                metrics.inc("registry_mirror_pending_total")

        # ---- channel profiles (2.6.0): the backend of streamscope.profiles.serve
        def current(self, source_id: str) -> dict[str, Any]:
            for item in cache.legacy_dicts(saved):
                if item["id"] == source_id:
                    return item
            raise channel_settings.UnknownChannel(source_id)

        def warning(self, source_id: str) -> str | None:
            obj = cache.by_source_id(source_id)
            reason = str(((obj or {}).get("status") or {}).get("reason") or "")
            return reason if reason.startswith(NOT_IN_EFFECT) else None

        def save(self, source_id: str, values: dict[str, Any]) -> dict[str, Any]:
            """Save some input settings the way POST /api/streams does, without answering the request."""
            data = {"id": source_id, **values}
            if ctx.primary:
                with ctx.session() as mgr:
                    mgr.save_stream(data)
                return values
            sh = shadow.save(cache, data)
            problem = shadow.precheck(sh)
            if problem:
                metrics.inc("registry_precheck_rejected_total")
                raise ValueError(problem)
            status, _, payload = legacy.request("POST", "/api/streams", json.dumps(data).encode(), "application/json")
            answer = self._json_of(payload)
            shadow.record(metrics, "save", source_id, shadow.compare_save(sh, status, answer))
            if status not in (200, 201) or not isinstance(answer, dict):
                text = answer.get("error") if isinstance(answer, dict) else None
                raise ValueError(text or "legacy-core did not save the input")
            self._wait({source_id: public_expected(answer)})
            return values

        # ------------------------------------------------------------------ GET / HEAD
        def do_GET(self) -> None:
            self._guard(self._get, (KeyError, ValueError, OSError, json.JSONDecodeError, StopIteration))

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                self._json({"status": "ready"} if ctx.ready() else {"status": "unavailable"}, 200 if ctx.ready() else 503)
            elif path == "/metrics":
                metrics.set("registry_follower_stale", 1 if ctx.follower.stale() else 0)
                metrics.set("registry_sources", len(cache))
                self._send(metrics.render().encode(), "text/plain; version=0.0.4", 200, {"Cache-Control": "no-store"})
            elif path == "/api/inputs/export":
                self._export(query, v1=False)
            elif path == "/v1/sources/-/export":
                self._export(query, v1=True)
            elif channel_settings.serve(self, settings_store, "GET", path):
                pass
            elif profiles.serve(self, settings_store, self, "GET", path):
                pass
            elif path == "/v1/sources/-/mirror":
                state = ctx.follower.get()
                self._json({"mode": cfg.mode, **state, "informer_synced": ctx.informer.synced if ctx.informer else True})
            elif path == "/v1/sources":
                self._mirror = "stale" if ctx.follower.stale() else "synced"
                self._json({"sources": [cache.describe(o) for o in cache.objects() if "sourceId" in (o.get("spec") or {})]})
            elif path.startswith("/v1/sources/") and path.count("/") == 3 and path != "/v1/sources/-":
                self._mirror = "stale" if ctx.follower.stale() else "synced"
                view = cache.view(unquote(path.split("/")[3]))
                self._json(view or {"error": "unknown input"}, 200 if view else 404)
            elif cfg.mode == "mirror" and not path.startswith("/v1/"):
                self._forward_relay()
            elif path.startswith("/v1/"):
                self._json({"error": "not found"}, 404)
            else:
                self._static(path)

        def _export(self, query: dict[str, str], v1: bool) -> None:
            fmt = query.get("format", "xls")
            if cfg.mode == "mirror" and not v1 and (ctx.follower.stale() or not ctx.ready()):
                self._relay(*self._forward())                 # parity first: legacy answers while the mirror is not trustworthy
                return
            self._mirror = "stale" if ctx.follower.stale() else "synced"
            body = spreadsheets.write_inputs(cache.legacy_dicts(), fmt)
            content_type = ("application/vnd.ms-excel" if fmt == "xls"
                            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self._send(body, content_type, headers={"Cache-Control": "no-store",
                                                    "Content-Disposition": f'attachment; filename="streaminsight-inputs.{fmt}"'})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:
            self._guard(self._post, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _post(self) -> None:
            path, _ = self._query()
            if expected_content.serve(self, settings_store, "POST", path):
                return
            if profiles.serve(self, settings_store, self, "POST", path):
                return
            if path == "/api/streams":
                self._save(self._parse(self._body()), None, v1=False)
            elif ENABLED_RE.fullmatch(path):
                self._enabled(path.split("/")[3], self._parse(self._body()), v1=False)
            elif path in ("/api/inputs/import", "/v1/sources/-/import"):
                self._import(path.startswith("/v1/"))
            elif path in ("/api/inputs/apply", "/v1/sources/-/apply"):
                self._apply(path.startswith("/v1/"))
            elif cfg.mode == "mirror" and not path.startswith("/v1/"):
                self._forward_relay()
            else:
                self._json({"error": "not found"}, 404)

        # ---- save (POST /api/streams, PUT /v1/sources/{id})
        def _save(self, data: Any, raw: bytes | None, v1: bool) -> None:
            if ctx.primary:
                with ctx.session() as mgr:
                    self._json(mgr.save_stream(data), 201)
                return
            if isinstance(data, dict):
                sh = shadow.save(cache, data)
                problem = shadow.precheck(sh)
                if problem:
                    metrics.inc("registry_precheck_rejected_total")
                    raise ValueError(problem)
            else:
                sh = None
            body = json.dumps(data).encode() if v1 else (raw if raw is not None else json.dumps(data).encode())
            status, headers, payload = legacy.request("POST", "/api/streams" if v1 else self.path, body, "application/json")
            answer = self._json_of(payload)
            if sh is not None:
                shadow.record(metrics, "save", data.get("id"), shadow.compare_save(sh, status, answer))
            if status in (200, 201) and isinstance(answer, dict) and isinstance(data, dict) and "id" in answer:
                self._wait({answer["id"]: public_expected(answer)})
            self._relay(status, headers, payload)

        def _enabled(self, source_id: str, data: Any, v1: bool) -> None:
            if ctx.primary:
                with ctx.session() as mgr:
                    self._json(mgr.set_enabled(source_id, bool(data.get("enabled"))))
                return
            if not isinstance(data, dict):
                self._relay(*self._forward(json.dumps(data).encode()))
                return
            flag = bool(data.get("enabled"))
            sh = shadow.enabled(cache, source_id, flag)
            problem = shadow.precheck(sh)
            if problem:
                metrics.inc("registry_precheck_rejected_total")
                raise ValueError(problem)
            status, headers, payload = legacy.request("POST", f"/api/streams/{source_id}/enabled", json.dumps(data).encode(),
                                                      "application/json")
            answer = self._json_of(payload)
            shadow.record(metrics, "enabled", source_id, shadow.compare_save(sh, status, answer))
            if status == 200 and isinstance(answer, dict):
                self._wait({source_id: public_expected(answer)})
            self._relay(status, headers, payload)

        # ---- import / apply
        def _import(self, v1: bool) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= spreadsheets.MAX_FILE_BYTES:
                self.close_connection = True
                raise ValueError("choose an Excel file no larger than 2 MiB")
            raw = self.rfile.read(length)
            rows = spreadsheets.read_inputs(raw)
            if ctx.primary:
                self._json({**ctx.primary_import(rows), "rows": rows})
                return
            sh = shadow.preview(cache, rows)
            status, headers, payload = legacy.request("POST", "/api/inputs/import", raw, self.headers.get("Content-Type"))
            shadow.record(metrics, "import", None, shadow.compare_import(sh, status, self._json_of(payload)))
            self._relay(status, headers, payload)

        def _apply(self, v1: bool) -> None:
            raw = self._body()
            data = self._parse(raw)
            rows = data.get("rows")
            if not isinstance(rows, list) or not 1 <= len(rows) <= spreadsheets.MAX_ROWS or not all(isinstance(r, dict) for r in rows):
                raise ValueError("provide a nonempty list of input rows")
            if data.get("confirmation") != "IMPORT":
                raise ValueError("confirm the input import")
            if ctx.primary:
                try:
                    result = ctx.primary_import(rows, True, data.get("revision"))
                except ValueError as exc:
                    if v1 and str(exc) == STALE_TEXT:
                        self._json({"error": STALE_TEXT}, 409)
                        return
                    raise
                self._json(result, 200 if result["applied"] else 400)
                return
            sh = shadow.preview(cache, rows)
            problem = shadow.precheck_changes(sh)
            if problem:
                metrics.inc("registry_precheck_rejected_total")
                raise ValueError(problem)
            status, headers, payload = legacy.request("POST", "/api/inputs/apply", raw, "application/json",
                                                      read_timeout=READ_TIMEOUT_APPLY_S)
            answer = self._json_of(payload)
            shadow.record(metrics, "apply", None, shadow.compare_import(sh, status, answer, applying=True))
            if status == 200 and isinstance(answer, dict) and answer.get("applied"):
                expected = {c["config"]["id"]: public_expected(c["config"]) for c in answer.get("changes", [])
                            if c["action"] != "unchanged"}
                self._wait(expected)
            if v1:
                status = self._v1_status(status, answer)
            self._relay(status, headers, payload)

        # ------------------------------------------------------------------ PUT (/v1/sources only)
        def do_PUT(self) -> None:
            self._guard(self._put, (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError))

        def _put(self) -> None:
            path, _ = self._query()
            if channel_settings.serve(self, settings_store, "PUT", path):
                return
            parts = path.split("/")
            if len(parts) == 4 and parts[:3] == ["", "v1", "sources"] and parts[3] != "-":
                source_id = unquote(parts[3])
                data = self._parse(self._body())
                if not isinstance(data, dict):
                    raise ValueError("send the input settings as a JSON object")
                if data.get("id", source_id) != source_id:
                    raise ValueError("id in the body must match the path")
                self._save({**data, "id": source_id}, None, v1=True)
            elif len(parts) == 5 and parts[:3] == ["", "v1", "sources"] and parts[4] == "enabled" and parts[3] != "-":
                source_id = unquote(parts[3])
                data = self._parse(self._body())
                if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
                    raise ValueError("enabled must be true or false")
                if cache.by_source_id(source_id) is None:
                    self._json({"error": "unknown input"}, 404)
                    return
                # set_enabled is save_stream({"id","enabled"}); using save keeps non-ASCII ids toggleable (legacy's regex is ASCII)
                self._save({"id": source_id, "enabled": data["enabled"]}, None, v1=True)
            else:
                self._json({"error": "not found"}, 404)

        # ------------------------------------------------------------------ DELETE
        def do_DELETE(self) -> None:
            self._guard(self._delete, (KeyError, TypeError, ValueError, OSError))

        def _delete(self) -> None:
            path, query = self._query()
            if expected_content.serve(self, settings_store, "DELETE", path):
                return
            parts = path.split("/")
            if parts[:3] == ["", "v1", "sources"] and len(parts) == 5 and parts[4] == "history" and parts[3] != "-":
                reset = query.get("reset_counters", "false").lower() in ("1", "true", "yes")
                status, answer = fanout.clear_history(cfg, cache, legacy, unquote(parts[3]), reset, ctx.owner_client, ctx.kube)
                self._json(answer, status)
            elif parts[:3] == ["", "v1", "sources"] and len(parts) == 4 and parts[3] != "-":
                source_id = unquote(parts[3])
                if ctx.primary:
                    with ctx.session() as mgr:
                        self._json({"deleted": mgr.delete_stream(source_id)})
                elif not source_id.isascii():
                    raise ValueError("legacy-core cannot delete a non-ASCII id; it is deleted after the cutover of this input")
                else:
                    self._delete_legacy_id(source_id, f"/api/streams/{source_id}")
            elif self.path.startswith("/api/streams/"):
                if ctx.primary:
                    with ctx.session() as mgr:
                        self._json({"deleted": mgr.delete_stream(self.path.rsplit("/", 1)[-1])})
                else:
                    self._delete_legacy_id(self.path.rsplit("/", 1)[-1], self.path)
            elif cfg.mode == "mirror" and not self.path.startswith("/v1/"):
                self._forward_relay()
            else:
                self._json({"error": "not found"}, 404)

        def _delete_legacy_id(self, source_id: str, target: str) -> None:
            sh = shadow.delete(cache, source_id)
            status, headers, payload = legacy.request("DELETE", target)
            answer = self._json_of(payload)
            shadow.record(metrics, "delete", source_id, shadow.compare_delete(sh, status, answer))
            if status == 200 and isinstance(answer, dict) and answer.get("deleted") is True:
                self._wait({source_id: None})
                removed.tell(cfg.metrics_url, unquote(source_id))
            self._relay(status, headers, payload)

    return Handler


def serve(cfg: Config, ctx: Context) -> int:
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(ctx))
    httpd.daemon_threads = True

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    log("api.listening", port=cfg.http_port, mode=cfg.mode, version=cfg.version)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        if ctx.informer:
            ctx.informer.stop()
    return 0
