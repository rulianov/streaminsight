"""media-catalog API: /api/files, /api/capture/{download,meta}, DELETE /api/capture, POST /api/upload of the monolith (app.py),
same shapes, status codes and error texts, plus the additive /v1/files and tus /v1/uploads contract. The handler subclasses
the monolith's ApiHandler and reuses _upload, _serve_file, _json, _query and the manager methods unchanged.
1.2.0 (cycle 20 W1c): the unified library `/api/library*` of the monolith (streamscope.library.Library, unchanged, on the
duck-typed manager) and the extended metadata on `PUT /v1/files/meta`."""
from __future__ import annotations

import json
import os
import re
import signal
import threading
import time
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
from streamscope.app import ApiHandler

from . import __version__
from streamscope.library import Library
from streamscope.monitor import clean_media_meta

from .adapters import Catalog, PgMetaStore, build_library, validate_deletable
from .config import Config
from .janitor import Janitor
from .legacy import Analyzer, Counters, Importer, InUseChecker, LegacyClient, Unavailable, WriteThrough
from .log import log
from .tus import TUS_VERSION, Reply, TusError, TusService
from .writeback import SyncedBody

SERVED_BY = "media-catalog"
UPLOAD_ID_PATH = re.compile(r"/v1/uploads/([^/]+)")
READY_DB_TTL_S = 2.0
MAX_SOURCE_CHARS = 8192          # legacy texts: "Triggered capture (<reason>) of input <name> (<id>)"; names are up to 4096 characters
V1_META_CLASSIC = {"path", "title", "reference", "description", "source"}     # the 1.1.0 body of PUT /v1/files/meta
MAX_ORIGIN_BYTES = 4096
MAX_CAPTURE_ORIGIN_BYTES = 16384      # 1.4.0: origin.kind == "capture" (member of a capture group, cycle 30) may be larger


class Fail(Exception):
    """An answer other than the generic 400: (status, message)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


@dataclass
class App:
    cfg: Config
    store: Any                               # PgStore
    catalog: Catalog
    legacy: LegacyClient
    importer: Importer
    writethrough: WriteThrough
    inuse: InUseChecker
    tus: TusService
    janitor: Janitor
    counters: Counters
    library: Library
    state: dict[str, Any] = field(default_factory=lambda: {"active": 0, "lock": threading.Lock(), "draining": False,
                                                             "db_ok": (-1e9, True, "")})


def build(cfg: Config, store: Any) -> App:
    counters = Counters()
    legacy = LegacyClient(cfg.legacy_url)
    writethrough = WriteThrough(legacy, counters)
    meta_store = PgMetaStore(store, writethrough.submit)
    catalog = Catalog(cfg, meta_store, Analyzer(cfg.analyze_url))
    tus = TusService(cfg, store, catalog)
    inuse = InUseChecker(cfg.inuse_urls)
    library = build_library(catalog, catalog.settings["pq_dir"], [remote_in_use(inuse, counters)])
    return App(cfg=cfg, store=store, catalog=catalog, legacy=legacy,
               importer=Importer(store, legacy, cfg.import_interval_s, counters), writethrough=writethrough,
               inuse=inuse, tus=tus, janitor=Janitor(store, tus, cfg.janitor_interval_s),
               counters=counters, library=library)


def remote_in_use(inuse: InUseChecker, counters: Counters) -> Any:
    """Library in-use check over HTTP (probe-gateway, ts-analysis, pq-service: CAT_INUSE_URLS). A checker that does not
    answer refuses the delete with 503, like DELETE /api/capture."""
    def check(path: Path) -> str | None:
        if not inuse.urls:
            return None
        try:
            busy, reason, _host = inuse.check(str(path))
        except Unavailable as exc:
            counters.add("inuse_unavailable")
            raise Fail(503, f"{exc} is unavailable; try again")
        return reason if busy else None
    return check


def clean_v1_meta(data: dict[str, Any]) -> dict[str, Any]:
    """PUT /v1/files/meta with extended keys (media-ingest, inbox, checksums): a partial update of the given fields with
    the monolith's validation for the editable ones and type checks for the machine-written ones."""
    fields = clean_media_meta({k: v for k, v in data.items() if k in ("title", "reference", "description", "role", "tags",
                                                                       "settings", "raw")})
    unknown = [k for k in data if k not in (*V1_META_CLASSIC, "role", "tags", "settings", "raw", "origin", "sha256",
                                             "sha256_size", "sha256_mtime")]
    if unknown:
        raise ValueError(f"unknown field {unknown[0]}")
    if "source" in data:
        if not isinstance(data["source"], str):
            raise ValueError("source must be text")
        if len(data["source"]) > MAX_SOURCE_CHARS:
            raise ValueError(f"source is longer than {MAX_SOURCE_CHARS} characters")
        if data["source"]:
            fields["source"] = data["source"]
    if "origin" in data:
        origin = data["origin"]
        limit = MAX_CAPTURE_ORIGIN_BYTES if isinstance(origin, dict) and origin.get("kind") == "capture" else MAX_ORIGIN_BYTES
        if not isinstance(origin, dict) or len(json.dumps(origin)) > limit:
            raise ValueError(f"origin must be an object of at most {limit} bytes")
        if origin.get("kind") == "capture" and "group" in origin and not isinstance(origin["group"], dict):
            raise ValueError("origin.group must be an object")
        fields["origin"] = data["origin"]
    if "sha256" in data:
        if not isinstance(data["sha256"], str) or not re.fullmatch(r"(|[0-9a-f]{64})", data["sha256"]):
            raise ValueError("sha256 must be 64 lowercase hex digits")
        fields["sha256"] = data["sha256"]
    if "sha256_size" in data:
        if type(data["sha256_size"]) is not int or data["sha256_size"] < 0:
            raise ValueError("sha256_size must be a byte count")
        fields["sha256_size"] = data["sha256_size"]
    if "sha256_mtime" in data:
        if type(data["sha256_mtime"]) not in (int, float):
            raise ValueError("sha256_mtime must be a number")
        fields["sha256_mtime"] = float(data["sha256_mtime"])
    return fields


def make_handler(app: App) -> type[ApiHandler]:
    cfg, catalog, state = app.cfg, app.catalog, app.state

    class Handler(ApiHandler):
        manager = catalog
        proxies = None
        indexes = None
        server_version = "media-catalog"
        disable_nagle_algorithm = True

        def log_message(self, fmt: str, *args: object) -> None:   # structured request log in _guard
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            self._sent: set[str] = set()
            super().send_response(code, message)

        def send_header(self, keyword: str, value: str) -> None:
            self._sent.add(keyword.lower())
            super().send_header(keyword, value)

        def end_headers(self) -> None:
            # `Expect: 100-continue` makes http.server call end_headers() without send_response() (cycle 4 finding).
            sent = self.__dict__.setdefault("_sent", set())
            if "x-served-by" not in sent:
                self.send_header("X-Served-By", SERVED_BY)
            if "x-si-pod" not in sent:
                self.send_header("X-SI-Pod", cfg.pod_name)
            if self.close_connection and "connection" not in sent:
                self.send_header("Connection", "close")       # tell the gateway: the unread body makes this connection unusable
            super().end_headers()

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > 1 << 20:
                self.close_connection = True          # the body is not read; do not reuse the connection
            return ApiHandler._request_json(self)

        # ---------------------------------------------------------------- dispatch
        def _guard(self, fn: Any, extra: tuple[type[BaseException], ...] = ()) -> None:
            started, self._status = time.time(), 0
            with state["lock"]:
                state["active"] += 1
            try:
                fn()
            except Fail as exc:
                self._json({"error": exc.message}, exc.status)
            except TusError as exc:
                self._tus_error(exc)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                self._json({"error": "database unavailable"}, 503)
            except (KeyError, ValueError, OSError, json.JSONDecodeError, *extra) as exc:
                self._json({"error": str(exc)}, 400)
            finally:
                with state["lock"]:
                    state["active"] -= 1
            path = self.path.split("?", 1)[0]
            if path not in ("/healthz", "/readyz"):
                log("http", method=self.command, path=path, status=self._status, ms=round((time.time() - started) * 1000, 1))

        def do_GET(self) -> None:
            self._guard(self._get, (StopIteration,))

        do_HEAD = do_GET

        def do_POST(self) -> None:
            self._guard(self._post, (TypeError,))

        def do_PUT(self) -> None:
            self._guard(self._put, (TypeError,))

        def do_PATCH(self) -> None:
            self._guard(self._patch)

        def do_DELETE(self) -> None:
            self._guard(self._delete, (TypeError,))

        def do_OPTIONS(self) -> None:
            self._guard(self._options)

        # ---------------------------------------------------------------- GET / HEAD
        def _get(self) -> None:
            path, query = self._query()
            upload = UPLOAD_ID_PATH.fullmatch(path)
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                self._ready()
            elif path == "/internal/status":
                self._json(status_doc(app))
            elif path == "/api/files":
                self._json({"roots": [str(r) for r in catalog.media_roots], "files": self._listing()})
            elif path in ("/api/capture/download", "/v1/files/content"):
                capture = catalog.capture_download(query.get("path", ""), query.get("format", "ts"))
                self._serve_file(capture, "application/vnd.tcpdump.pcap" if capture.suffix == ".pcap"
                                 else "application/octet-stream", download=True)
            elif path == "/v1/files":
                self._json({"files": self._v1_listing(query.get("root"))})
            elif path == "/v1/files/meta":
                self._json(self._v1_meta(query.get("path")))
            # ---- cycle 20 W1c: the monolith's library (same routes and handling as app.py)
            elif path == "/api/library":
                self._json(app.library.list(query.get("kind") or "all", query.get("q", ""), query.get("role", ""),
                                            query.get("tag", ""), query.get("root", ""),
                                            int(query.get("limit") or 3000)))
            elif path == "/api/library/meta":
                self._json(app.library.meta(query.get("path")))
            elif path == "/v1/resolve":
                self._json(self._resolve(self._media(query.get("path"))))
            elif upload and self.command == "HEAD":
                self._tus_check()
                self._tus_send(app.tus.head(upload.group(1)))
            elif upload:
                self._json(app.tus.info(upload.group(1)))
            else:
                self.send_error(404)       # the monolith falls through to its static handler: plain 404

        def _listing(self) -> list[dict[str, Any]]:
            items = catalog.list_media()
            imp = app.importer
            if items and imp.due_on_demand(max(i["mtime"] for i in items)) and imp.import_once(read_s=2.0) is not None:
                # A recording that legacy-core just titled is listed with its title on the first request.
                meta = catalog.store.capture_meta()
                for item in items:
                    item["meta"] = meta.get(str(Path(item["path"]).resolve()))
            return items

        def _v1_listing(self, root: str | None) -> list[dict[str, Any]]:
            if root is not None and root not in ("captures", "uploads"):
                raise ValueError("root must be captures or uploads")
            out = []
            for item in self._listing():
                name = catalog.root_name(item["root"])
                if root is not None and name != root:
                    continue
                relative = Path(item["path"]).relative_to(item["root"]).as_posix()
                out.append({"key": f"{name}/{relative}", "root": name, "name": item["name"], "size": item["size"],
                            "mtime": item["mtime"], "path": item["path"], "pcap_available": item["pcap_available"],
                            "deletable": item["deletable"], "meta": item["meta"]})
            return out

        def _v1_meta(self, value: Any) -> dict[str, Any] | None:
            """1.2.0: the library's row (all fields, effective_role, sha256_verified) for any library path (inbox and PQ
            folders included); a capture/upload path outside the library roots keeps the 1.1.0 lookup."""
            try:
                return app.library.meta(value)
            except ValueError:
                return app.store.get_meta(str(self._media(value)))

        def _resolve(self, file_path: Path) -> dict[str, Any]:
            root = next(r for r in catalog.media_roots if file_path.is_relative_to(r))
            stat = file_path.stat()
            return {"key": f"{catalog.root_name(root)}/{file_path.relative_to(root).as_posix()}", "path": str(file_path),
                    "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}

        def _ready(self) -> None:
            if state["draining"]:
                self._json({"status": "unavailable", "error": "shutting down"}, 503)
                return
            try:
                staging = cfg.staging_path
                if not os.access(staging, os.W_OK | os.X_OK):
                    raise OSError(f"{staging} is not writable")
                for directory in (catalog.capture_dir, catalog.upload_dir):
                    if not os.access(directory, os.R_OK | os.X_OK):
                        raise OSError(f"{directory} is not readable")
                checked, ok, error = state["db_ok"]
                if time.monotonic() - checked > READY_DB_TTL_S:
                    try:
                        app.store.ping()
                        ok, error = True, ""
                    except Exception as exc:
                        ok, error = False, "database unavailable"
                        log("ready.db", level="warning", error=str(exc).strip()[:200])
                    state["db_ok"] = (time.monotonic(), ok, error)
                if not ok:
                    raise OSError(error)
            except OSError as exc:
                self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
            else:
                self._json({"status": "ready"})

        # ---------------------------------------------------------------- POST / PUT / PATCH / OPTIONS
        def _post(self) -> None:
            path, _ = self._query()
            if path == "/api/upload":
                try:
                    part = catalog.upload_dir / f".{Path(self.headers.get('X-Filename', 'capture.ts')).name}.part"
                    body = self.rfile = SyncedBody(self.rfile, part)   # async fsync every 128 MiB: back-pressure and a small cgroup page cache (writeback.py)
                    try:
                        self._upload()                # ApiHandler._upload, unbound and unchanged
                    finally:
                        body.close()
                except BaseException:
                    self.close_connection = True      # the body may be unread or half read: never reuse the connection
                    raise
            elif path == "/api/capture/meta":
                data = self._request_json()
                self._json(catalog.set_capture_meta(data["path"], data))
            elif path == "/v1/uploads":
                self._tus_check()
                self._tus_send(app.tus.create(self.headers))
            elif path == "/api/library/meta/bulk":
                data = self._request_json()  # read first: the connection stays usable after a refusal
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send the change as application/json")
                self._json(app.library.bulk_meta(data))
            else:
                self._json({"error": "not found"}, 404)

        def _put(self) -> None:
            path, _ = self._query()
            if path == "/api/library/meta":
                data = self._request_json()  # read first: the connection stays usable after a refusal
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send the metadata as application/json")
                self._json(app.library.put_meta(data))
            elif path == "/v1/files/meta" and not set(self._peek_json()) <= V1_META_CLASSIC:
                # 1.2.0 (additive): any extended key makes it a partial update of exactly the given fields.
                data = self._peek_json()
                target = app.library.resolve(data.get("path"))[0] if isinstance(data.get("path"), str) else None
                if target is None:
                    raise ValueError("path is required")
                fields = clean_v1_meta({k: v for k, v in data.items() if k != "path"})
                catalog.store.update_media_meta(str(target), fields)
                self._json(app.library.meta(str(target)))
            elif path == "/v1/files/meta":
                data = self._peek_json()
                # 1.1.0 (additive, cycle 12): probe pods send the `source` text legacy stores next to a capture
                # ("Live recording of input X"). Optional; absent or empty keeps the stored value (SET_META_SQL).
                source = data.get("source")
                if source is not None and not isinstance(source, str):
                    raise ValueError("source must be text")
                if source is not None and len(source) > MAX_SOURCE_CHARS:
                    raise ValueError(f"source is longer than {MAX_SOURCE_CHARS} characters")
                self._json(catalog.set_capture_meta(data["path"], data, source=source))
            else:
                self._json({"error": "not found"}, 404)

        def _patch(self) -> None:
            path, _ = self._query()
            upload = UPLOAD_ID_PATH.fullmatch(path)
            if not upload:
                self.close_connection = True
                self._json({"error": "not found"}, 404)
                return
            self._tus_check()
            try:
                reply = app.tus.patch(self.rfile, self.headers, upload.group(1), self.connection.settimeout)
            finally:
                try:
                    self.connection.settimeout(None)
                except OSError:
                    pass
            self._tus_send(reply)

        def _options(self) -> None:
            path, _ = self._query()
            if path == "/v1/uploads":
                self._tus_send(app.tus.options())
            else:
                self._json({"error": "not found"}, 404)

        def _peek_json(self) -> dict[str, Any]:
            """The request body as a JSON object, read once per request."""
            if "_body" not in self.__dict__:
                data = self._request_json()
                if not isinstance(data, dict):
                    raise ValueError("send a JSON object")
                self._body = data
            return self._body

        # ---------------------------------------------------------------- DELETE
        def _delete(self) -> None:
            path, query = self._query()
            upload = UPLOAD_ID_PATH.fullmatch(path)
            if self.path == "/api/capture":
                self._delete_capture(self._request_json()["path"])
            elif path == "/api/library/file":
                body = self._request_json() if int(self.headers.get("Content-Length", "0")) else {}
                self._json(app.library.delete(body.get("path") or query.get("path")))
            elif path == "/v1/files":
                self._delete_capture(query.get("path") or "")
            elif upload:
                self._tus_check()
                self._tus_send(app.tus.terminate(upload.group(1)))
            else:
                self._json({"error": "not found"}, 404)

        def _delete_capture(self, path: str) -> None:
            """Validate as legacy does, ask the in-use checkers, delegate the unlink to legacy-core (design 2.5)."""
            file_path = validate_deletable(catalog, path)
            if app.inuse.urls:
                try:
                    busy, reason, _host = app.inuse.check(str(file_path))
                except Unavailable as exc:
                    raise Fail(503, f"{exc} is unavailable; try again")
                if busy:
                    raise ValueError(reason)
            if not app.legacy.enabled:
                # Legacy off (CAT_LEGACY_URL empty, cycle 16a): unlink here, answer in legacy's own shape.
                try:
                    size = file_path.stat().st_size
                    file_path.unlink()
                except FileNotFoundError:
                    raise ValueError("capture file does not exist or is not a transport stream")
                catalog.store.delete_capture_meta(str(file_path))
                self._json({"deleted": True, "path": str(file_path), "bytes": size})
                return
            try:
                status, raw = app.legacy.delete_capture(str(file_path))
            except Unavailable:
                app.counters.add("delete_legacy_unavailable")
                raise Fail(503, "legacy-core is unavailable; try again")
            if status not in (200, 400):
                app.counters.add("delete_legacy_unavailable")
                raise Fail(503, "legacy-core is unavailable; try again")
            if status == 200:
                catalog.store.delete_capture_meta(str(file_path))
            self._send(raw, "application/json", status)         # legacy's own answer, byte for byte

        # ---------------------------------------------------------------- tus plumbing
        def _tus_check(self) -> None:
            if self.headers.get("Tus-Resumable") != TUS_VERSION:
                raise TusError(412, f"Tus-Resumable must be {TUS_VERSION}", {"Tus-Version": TUS_VERSION}, close=True)

        def _tus_error(self, exc: TusError) -> None:
            if exc.close:
                self.close_connection = True
            self._tus_send(Reply(exc.status, exc.headers, {"error": exc.message}))

        def _tus_send(self, reply: Reply) -> None:
            if reply.close:
                self.close_connection = True
            headers = {"Cache-Control": "no-store", "Tus-Resumable": TUS_VERSION, **reply.headers}
            if reply.body is None or self.command == "HEAD" or reply.status == 204:
                self.send_response(reply.status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(json.dumps(reply.body, separators=(",", ":"), default=str).encode(), "application/json",
                       reply.status, headers)

    return Handler


def status_doc(app: App) -> dict[str, Any]:
    """GET /internal/status (not routed by the gateway; the tester calls the pod IPs)."""
    return {"service": SERVED_BY, "version": __version__, "pod": app.cfg.pod_name, "pod_ip": app.cfg.pod_ip,
            "active": app.state["active"], "counters": app.counters.snapshot(),
            "importer": {"enabled": app.importer.enabled, "last_ok": app.importer.last_ok},
            "writethrough_pending": app.writethrough.pending(), "inuse_checkers": list(app.inuse.urls),
            "legacy_extended": app.legacy.extended, "library_roots": [r.id for r in app.library.roots.roots],
            "quotas": app.tus.quotas,
            "throttle_mb_per_s": app.cfg.upload_write_mbps}


def serve(cfg: Config, store: Any) -> int:
    if os.environ.get("CAT_AUTO_MIGRATE") == "1":
        log("migrate.done", schema_version=store.migrate())
    try:
        cfg.staging_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:                    # /readyz reports an unwritable staging dir; the pod stays out of rotation
        log("staging.mkdir", level="error", error=str(exc))
    app = build(cfg, store)
    try:
        app.library.roots.ensure()            # pq/references, pq/outputs, pq/inbox/{references,encodes,other}
    except OSError as exc:
        log("library.mkdir", level="warning", error=str(exc))
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), make_handler(app))
    httpd.daemon_threads = True
    app.tus.start()
    app.importer.start()
    app.writethrough.start()
    app.janitor.start()

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping", active=app.state["active"])
        app.state["draining"] = True
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, capture_dir=cfg.capture_dir, upload_dir=cfg.upload_dir,
        staging_dir=cfg.staging_dir, legacy_url=cfg.legacy_url, inuse=list(cfg.inuse_urls), pod=cfg.pod_name,
        version=__version__)
    httpd.serve_forever()
    deadline = time.time() + cfg.drain_s          # in-flight transfers run on (terminationGracePeriodSeconds covers it)
    while app.state["active"] > 0 and time.time() < deadline:
        time.sleep(0.2)
    if app.state["active"] > 0:                   # drain over: running PATCHes fsync, record their offset and close
        app.tus.abort.set()
        grace = time.time() + 5
        while app.state["active"] > 0 and time.time() < grace:
            time.sleep(0.1)
    app.importer.halt.set()
    app.janitor.halt.set()
    app.writethrough.halt = True
    return 0
