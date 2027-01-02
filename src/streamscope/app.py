from __future__ import annotations

import argparse
import gzip
import io
import json
import mimetypes
import math
import os
import re
import signal
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version as metadata_version
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import api_ext, history, incident_api, media, pestable, psi_export, scte35_watch, share, spreadsheets, tr101290
from .capturegroup import NoSuchGroup
from .monitor import MonitorManager, clean_capture_meta, network_interfaces
from .media_jobs import MediaJobs
from .mediacache import MediaCache
from .pq_jobs import PqJobs
from .pq_reports import PqReports
from .library import Library, LibraryRoots, pq_in_use
from .uploads import TUS_VERSION, ContentCheckedUploads, Reply, TusError, TusUploads
from .ingest import Conflict, IngestManager, apply_inplace_roots
from .inbox import InboxWatcher
from .upload_servers import UploadServers

MAX_UPLOAD_BYTES = 50 << 30
TUS_UPLOAD_PATH = re.compile(r"/v1/uploads/([^/]+)")
GZIP_MIN_BYTES = 32 << 10          # JSON answers above this are gzipped when the client accepts it (cycle 23 U5)
INGEST_PREFIXES = ("/api/ingest/", "/api/upload-servers", "/api/inbox")
DECODE_SLOTS = threading.BoundedSemaphore(media.DECODE_CONCURRENCY)


def history_window(query: dict[str, str], default: int = 900) -> tuple[float, float]:
    until = float(query.get("until", time.time()))
    since = float(query["since"]) if "since" in query else until - max(10, min(int(query.get("seconds", default)), 30 * 86400))
    if not all(math.isfinite(value) for value in (since, until)) or since < 0 or until <= since or until - since > 30 * 86400:
        raise ValueError("choose a valid time window of up to 30 days")
    return since, until


class IndexCache:
    def __init__(self, size: int = 16) -> None:
        self.items: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
        self.size = size
        self.lock = threading.Lock()

    def get(self, path: Path, stream: int, cache_dir: Path) -> dict[str, Any]:
        key = (str(path), stream, path.stat().st_mtime_ns)
        with self.lock:
            if key in self.items:
                self.items.move_to_end(key)
                return self.items[key]
        index = media.frame_index(path, stream, cache_dir)
        with self.lock:
            self.items[key] = index
            while len(self.items) > self.size:
                self.items.popitem(last=False)
        return index


# Explicit types for the icon/manifest files (independent of the host's mime tables).
STATIC_TYPES = {
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}
STATIC_CACHED = set(STATIC_TYPES)


class ApiHandler(BaseHTTPRequestHandler):
    jobs: MediaJobs
    pq: PqJobs
    pq_reports: PqReports
    library: Library
    tus: TusUploads
    ingest: IngestManager
    upload_servers: UploadServers
    inbox: InboxWatcher
    manager: MonitorManager
    proxies: media.ProxyManager
    cache: MediaCache
    indexes = IndexCache()
    static_root = files("streamscope").joinpath("static")
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        if self.manager.settings.get("access_log", False):
            print(f"{self.address_string()} {fmt % args}")

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            pass

    # ------------------------------------------------------------ helpers
    def _send(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {"Cache-Control": "no-store"}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: object, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._send_json_bytes(json.dumps(data, separators=(",", ":"), default=str).encode(), status, headers)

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
        """A JSON body, gzipped (level 5) when it is larger than GZIP_MIN_BYTES and the request accepts gzip."""
        out = {"Cache-Control": "no-store", **(headers or {})}
        if len(body) > GZIP_MIN_BYTES:
            out["Vary"] = "Accept-Encoding"
            if self._accepts_gzip():
                body = gzip.compress(body, 5, mtime=0)
                out["Content-Encoding"] = "gzip"
        self._send(body, "application/json", status, out)

    def _delete_capture(self, value: Any) -> dict:
        """DELETE /api/capture: the library's in-use checks (picture-quality queue) run before the capture delete."""
        if isinstance(value, str) and value and "\0" not in value:
            resolved = Path(value).expanduser().resolve()
            for check in self.library.in_use:
                refusal = check(resolved)
                if refusal:
                    raise ValueError(refusal)
        return self.manager.delete_capture(value)

    def _request_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 1 << 20:
            raise ValueError("request body too large")
        return json.loads(self.rfile.read(length) or b"{}")

    def _query(self) -> tuple[str, dict[str, str]]:
        parsed = urlparse(self.path)
        return parsed.path, {
            key: values[0] for key, values in parse_qs(parsed.query).items()
        }

    def _media(self, value: str | None) -> Path:
        if not value:
            raise ValueError("path is required")
        try:
            return self.manager.resolve_media(value)
        except ValueError:
            # a page or link still holding a PQ inbox path of a file that was picked up since (cycle 21 fix)
            inbox = getattr(type(self), "inbox", None)
            moved = inbox.moved_path(value) if inbox is not None else None
            if moved is None:
                raise
            return self.manager.resolve_media(moved)

    def _index(self, path: Path, stream: str | None) -> dict[str, Any]:
        return self.indexes.get(path, int(stream or 0), self.manager.cache_dir)

    # ------------------------------------------------------------ routes
    def do_GET(self) -> None:
        path, query = self._query()
        if path.startswith("/api/reports"):  # cycle 22: live-stream reports
            return self._reports("GET", path, query)
        try:
            if path == "/api/status":
                self._json(self.manager.status(lite=query.get("lite") == "1"))
            elif path == "/api/health":
                range_s = min(max(float(query.get("range") or 900), 300), 30 * 86400)
                health = self.manager.health(range_s)
                cache = getattr(type(self), "cache", None)
                if cache is not None:
                    health["cache"] = cache.health_block()  # cycle 24: media cache state, sizes, counters
                self._json(health)
            # ---- cycle 24: media cache management (Admin > Maintenance)
            elif path == "/api/cache":
                self._json(self.cache.usage())
            elif path == "/api/cache/results":
                self._json(self.cache.results(query.get("any") == "1"))
            elif path == "/api/cache/pins":
                self._json(self.cache.pin_state(self._media(query.get("path"))))
            elif path == "/api/notifications":
                self._json(self.manager.notifier.public())
            elif path == "/api/inputs/export":
                format = query.get("format", "xls")
                with self.manager.lock:
                    inputs = list(self.manager.settings.get("streams", []))
                body = spreadsheets.write_inputs(inputs, format)
                content_type = (
                    "application/vnd.ms-excel"
                    if format == "xls"
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                )
                self._send(
                    body,
                    content_type,
                    headers={
                        "Cache-Control": "no-store",
                        "Content-Disposition": f'attachment; filename="streaminsight-inputs.{format}"',
                    },
                )
            elif path == "/api/interfaces":
                self._json(network_interfaces())
            elif path in {
                "/api/alarms/list",
                "/api/alarms/summary",
                "/api/alarms/timeline",
                "/api/alarms/spans",
            }:
                self._json(self._alarm_report(path.rsplit("/", 1)[-1], query))
            elif path == "/api/alarms/facets":
                self._json(
                    self.manager.store.alarm_facets(
                        float(query["since"]) if query.get("since") else None
                    )
                )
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
                rows = self.manager.store.scte35_list(
                    filters, min(int(query.get("limit", 2000)), 10000), fields, meta
                )
                self._json(rows, headers={"X-SI-Truncated": "1"} if meta.get("truncated") else None)
            elif re.fullmatch(r"/api/scte35/[0-9]{1,18}", path):
                item = self.manager.store.scte35_event(int(path.rsplit("/", 1)[-1]))
                self._json(item or {"error": "SCTE-35 event not found"}, 200 if item else 404)
            elif path.startswith("/api/streams/") and path.endswith("/thumbnail"):
                stream_id = path.split("/")[3]
                profile, image = self.manager.thumbnail(stream_id)
                if image:
                    age = profile.get("age_s", 0) or 0
                    self._send(
                        image,
                        "image/jpeg",
                        headers={
                            "Cache-Control": "no-store",
                            "X-Thumbnail-Age": str(age),
                            "X-Thumbnail-Program": str(profile.get("program", "")),
                            "X-Thumbnail-PID": str(profile.get("pid", "")),
                        },
                    )
                elif not profile.get("eligible"):
                    self._json(profile, 200)
                else:
                    self._json(profile, 202)
            elif path in {
                "/api/metrics",
                "/api/alarms",
                "/api/scte35",
                "/api/analyses",
            }:
                table = path.rsplit("/", 1)[-1]
                since = float(query["since"]) if "since" in query else None
                limit = min(int(query.get("limit", 500)), 5000)
                rows = self.manager.store.rows(
                    table, query.get("stream_id"), since, limit
                )
                if table == "analyses":
                    for row in rows:
                        if row["id"] in self.manager.progress:
                            row["progress"] = self.manager.progress[row["id"]]
                self._json(rows)
            elif path.startswith("/api/analysis/") and path.endswith(
                ("/psi.xml", "/psi.bin")
            ):
                self._psi_export(path, query)
            elif path.startswith("/api/analysis/") and path.endswith("/pes-table"):
                self._pes_table(path, query)
            elif path.startswith("/api/analysis/"):
                item = self.manager.store.analysis(int(path.rsplit("/", 1)[-1]))
                if item and item.get("result"):
                    item = {**item, "result": pestable.public_result(item["result"])}
                self._json(item or {"error": "not found"}, 200 if item else 404)
            elif path.startswith("/api/streams/") and path.endswith("/pidstats"):
                seconds = max(10, min(int(query.get("seconds", 900)), 3600))
                self._json(self.manager.pid_stats(path.split("/")[3], seconds))
            elif path.startswith("/api/streams/") and path.endswith("/srt"):
                since, until = history_window(query)
                self._json(self.manager.srt_report(path.split("/")[3], since, until))
            elif path.startswith("/api/streams/") and path.endswith(("/series", "/bitrates")) and query.get("format") == "columns":
                self._history_columns(path, query)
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
            elif path == "/api/capture/download":
                capture = self.manager.capture_download(
                    query.get("path", ""), query.get("format", "ts")
                )
                self._serve_file(
                    capture,
                    (
                        "application/vnd.tcpdump.pcap"
                        if capture.suffix == ".pcap"
                        else "application/octet-stream"
                    ),
                    download=True,
                )
            elif path == "/api/files":
                self._json(
                    {
                        "roots": [str(r) for r in self.manager.media_roots],
                        "files": self.manager.list_media(),
                    }
                )
            elif path == "/api/audio":
                self._json(self.manager.audio_levels(query.get("path") or ""))
            elif path.startswith("/api/media/jobs/"):
                self._json(self.jobs.status(path.rsplit("/", 1)[-1]))
            elif path == "/api/pq/files":
                self._json(self.pq.files())
            elif path == "/api/pq/probe":
                self._json(self.pq.probe(query.get("path")))
            elif path == "/api/pq/jobs":
                self._json(self.pq.list())
            elif re.fullmatch(r"/api/pq/jobs/[0-9a-f-]+/csv", path):
                name, body = self.pq.csv(path.split("/")[4])
                self._send(body, "text/csv; charset=utf-8", headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
                    "Cache-Control": "no-store"})
            elif re.fullmatch(r"/api/pq/jobs/[0-9a-f-]+", path):
                self._json(self.pq.get(path.rsplit("/", 1)[-1]))
            elif path.startswith("/api/media/captions/"):
                parts = path.split("/")
                if len(parts) != 6:
                    raise ValueError("invalid caption export path")
                self._serve_file(self.jobs.artifact(parts[4], parts[5]), "application/octet-stream", download=True)
            elif path == "/api/media/info":
                self._json(
                    media.probe(self._media(query.get("path")), self.manager.cache_dir)
                )
            elif path == "/api/media/index":
                index = self._index(self._media(query.get("path")), query.get("stream"))
                self._json({k: v for k, v in index.items() if k != "seek"})
            elif path == "/api/media/frame":
                self._frame(query)
            elif path == "/api/media/metrics":
                self._metrics(query)
            elif path.startswith("/api/media/proxy/"):
                self._json(self.proxies.status(path.rsplit("/", 1)[-1]))
            elif path.startswith("/media/proxy/") and path.endswith(".mp4"):
                # cycle 24: one open() under a playback lease (no is_file-then-open race); a proxy removed by the
                # cache cleaner answers 404 {"missing": true} and the player requests it again
                handle = self.proxies.open(path.rsplit("/", 1)[-1][:-4])
                if handle is None:
                    self._json({"error": "playback proxy not found; request it again", "missing": True}, 404)
                else:
                    self._serve_handle(handle, "proxy.mp4", "video/mp4")
            # ---- cycle 20 W1/W3: media library and tus uploads
            elif path == "/api/library":
                self._json(self.library.list(query.get("kind") or "all", query.get("q", ""), query.get("role", ""),
                                             query.get("tag", ""), query.get("root", ""),
                                             int(query.get("limit") or 3000)))
            elif path == "/api/library/meta":
                self._json(self.library.meta(query.get("path")))
            # ---- cycle 20 W5/W9: file sources, upload servers, inbox
            elif path.startswith(INGEST_PREFIXES):
                self._ingest_api("GET", path, query)
            elif TUS_UPLOAD_PATH.fullmatch(path):
                upload_id = TUS_UPLOAD_PATH.fullmatch(path).group(1)
                if self.command == "HEAD":
                    self._tus(lambda: self.tus.head(upload_id))
                else:
                    self._tus(lambda: Reply(200, {}, self.tus.info(upload_id)), check=False)
            # ---- cycle 20 W6: PQ reports (docs/cycle20-w6-report-api.md)
            elif path == "/api/pq/reports/capabilities":
                self._json(self.pq_reports.capabilities())
            elif path == "/api/pq/report-templates":
                self._json(self.pq_reports.templates())
            elif path == "/api/pq/reports":
                self._json(self.pq_reports.list())
            elif re.fullmatch(r"/api/pq/reports/[0-9a-f-]+/download", path):
                self._pq_report_download(path.split("/")[4], query)
            elif re.fullmatch(r"/api/pq/reports/[0-9a-f-]+", path):
                self._json(self.pq_reports.get(path.rsplit("/", 1)[-1]))
            else:
                self._static(path)
        except (
            KeyError,
            ValueError,
            OSError,
            json.JSONDecodeError,
            StopIteration,
        ) as exc:
            self._json({"error": str(exc)}, 400)

    do_HEAD = do_GET

    def do_POST(self) -> None:
        path, _ = self._query()
        if path.startswith("/api/reports"):  # cycle 22: live-stream reports
            return self._reports("POST", path, {})
        try:
            if path == "/api/inputs/import":
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= spreadsheets.MAX_FILE_BYTES:
                    self.close_connection = True
                    raise ValueError("choose an Excel file no larger than 2 MiB")
                rows = spreadsheets.read_inputs(self.rfile.read(length))
                self._json({**self.manager.import_streams(rows), "rows": rows})
            elif path == "/api/media/align":
                data = self._request_json()
                search = float(data.get("search_s", 60))
                if not math.isfinite(search) or not 1 <= search <= 120:
                    raise ValueError("Alignment search must be between 1 and 120 seconds")
                convert = data.get("allow_rate_conversion", False)
                if type(convert) is not bool:
                    raise ValueError("allow_rate_conversion must be true or false")
                anchors = data.get("anchors") or []
                if not isinstance(anchors, list) or len(anchors) > 50 or not all(
                        isinstance(item, dict) and all(type(item.get(key)) is int and item[key] >= 0
                                                       for key in ("a_frame", "b_frame")) for item in anchors):
                    raise ValueError("anchors must be a list of up to 50 {a_frame, b_frame} picture numbers")
                # "method" keys the job cache, so results of the old constant-offset matcher are not reused.
                self._json(self.jobs.request("align", {"a": str(self._media(data.get("a"))), "b": str(self._media(data.get("b"))),
                           "as": int(data.get("as", 0)), "bs": int(data.get("bs", 0)), "search_s": search,
                           "allow_rate_conversion": convert,
                           "anchors": [{"a_frame": a["a_frame"], "b_frame": a["b_frame"]} for a in anchors],
                           "method": "framealign-v2", "cache_dir": str(self.manager.cache_dir)}), 202)
            elif path == "/api/media/captions":
                data = self._request_json()
                self._json(self.jobs.request("captions", {"path": str(self._media(data.get("path"))),
                           "cache_dir": str(self.manager.cache_dir)}), 202)
            elif path == "/api/pq/jobs":
                self._json(self.pq.submit(self._pq_snapshots(self._request_json())), 202)
            elif path == "/api/inputs/apply":
                data = self._request_json()
                rows = data.get("rows")
                if (
                    not isinstance(rows, list)
                    or not 1 <= len(rows) <= spreadsheets.MAX_ROWS
                    or not all(isinstance(row, dict) for row in rows)
                ):
                    raise ValueError("provide a nonempty list of input rows")
                if data.get("confirmation") != "IMPORT":
                    raise ValueError("confirm the input import")
                result = self.manager.import_streams(rows, True, data.get("revision"))
                self._json(result, 200 if result["applied"] else 400)
            elif path == "/api/streams":
                self._json(self.manager.save_stream(self._request_json()), 201)
            elif path in ("/api/notifications", "/api/notifications/test", "/api/notifications/preview"):
                data = self._request_json()
                # JSON-only forces a CORS preflight, so other sites cannot change destinations.
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send settings as application/json")
                if path.endswith("/test"):
                    self._json(self.manager.notifier.test({**(data.get("channel") or {}), "test_to": data.get("test_to", "")}))
                elif path.endswith("/preview"):
                    self._json(self.manager.notifier.preview(data))
                else:
                    self._json(self.manager.notifier.save(data.get("settings") or {}, data.get("revision")))
            elif re.fullmatch(r"/api/streams/[A-Za-z0-9_-]+/enabled", path):
                self._json(
                    self.manager.set_enabled(
                        path.split("/")[3], bool(self._request_json().get("enabled"))
                    )
                )
            elif path == "/api/capture":
                data = self._request_json()
                if data.get("mode", "buffer") == "record":
                    duration = data.get("duration_s")
                    self._json(
                        self.manager.start_recording(
                            data["stream_id"],
                            float(duration) if duration else None,
                            bool(data.get("include_buffer", False)),
                            bool(data.get("analyze", True)),
                            data.get("meta"),
                        ),
                        202,
                    )
                else:
                    capture = self.manager.capture_buffer(
                        data["stream_id"], data.get("meta")
                    )
                    analysis_id = (
                        self.manager.analyze_async(capture)
                        if data.get("analyze", True)
                        else None
                    )
                    self._json({"path": str(capture), "analysis_id": analysis_id}, 201)
            elif path == "/api/capture/stop":
                self._json(
                    self.manager.stop_recording(self._request_json()["stream_id"])
                )
            elif path == "/api/capture/meta":
                data = self._request_json()
                self._json(self.manager.set_capture_meta(data["path"], data))
            elif path == "/api/capture/trigger":
                data = self._request_json()
                self._json(self.manager.arm_trigger(data["stream_id"], data), 201)
            elif path == "/api/audio":
                data = self._request_json()
                self._json(
                    self.manager.audio_levels(
                        data.get("path") or "",
                        start=True,
                        force=bool(data.get("force")),
                    ),
                    202,
                )
            elif path == "/api/analyze":
                self._json(
                    {
                        "analysis_id": self.manager.analyze_async(
                            self._request_json()["path"]
                        )
                    },
                    202,
                )
            elif path == "/api/upload":
                self._upload()
            elif path == "/api/media/proxy":
                data = self._request_json()
                source = self._media(data.get("path"))
                deint = data.get("deint", data.get("deinterlace"))
                try:
                    proxy = self.proxies.request(
                        source, int(data.get("stream", 0)), deint, data.get("parity"), int(data.get("width", 1280))
                    )
                except media.NoSpace as exc:  # cycle 24: emergency floor, the disk is kept for captures
                    self._json({"error": str(exc), "no_space": True}, 503)
                    return
                self._json(proxy, 202)
            # ---- cycle 24: media cache management
            elif path == "/api/cache/plan":
                self._json(self.cache.plan(self._request_json()))
            elif path == "/api/cache/clean":
                self._json(self.cache.clean(self._request_json()))
            elif path == "/api/cache/pins":
                data = self._request_json()
                self._json(self.cache.pins(data, self._media(data.get("path"))))
            elif path == "/api/cache/results/clean":
                self._json(self.cache.clean_results(self._request_json()))
            # ---- cycle 20 W1/W3: media library and tus uploads
            elif path == "/api/library/meta/bulk":
                data = self._request_json()  # read first: the connection stays usable after a refusal
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send the change as application/json")
                self._json(self.library.bulk_meta(data))
            elif path == "/v1/uploads":
                self._tus(lambda: self.tus.create(self.headers))
            # ---- cycle 20 W6: PQ reports
            elif path == "/api/pq/report-templates":
                self._json(self.pq_reports.save_template(self._request_json()), 201)
            elif path == "/api/pq/reports":
                self._json(self.pq_reports.create(self._request_json()), 202)
            elif path == "/api/pq/reports/preview":
                self._send(self.pq_reports.preview(self._request_json()), "text/html; charset=utf-8", headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'"})
            # ---- cycle 20 W5/W9: file sources, upload servers, inbox
            elif path.startswith(INGEST_PREFIXES):
                self._ingest_api("POST", path, {})
            else:
                self._json({"error": "not found"}, 404)
        except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, 400)

    def do_DELETE(self) -> None:
        try:
            # ---- cycle 20 W1/W3: media library and tus uploads
            path, query = self._query()
            if path.startswith("/api/reports"):  # cycle 22: live-stream reports
                return self._reports("DELETE", path, query)
            if path == "/api/library/file":
                body = self._request_json() if int(self.headers.get("Content-Length", "0")) else {}
                self._json(self.library.delete(body.get("path") or query.get("path")))
            elif TUS_UPLOAD_PATH.fullmatch(path):
                self._tus(lambda: self.tus.terminate(TUS_UPLOAD_PATH.fullmatch(path).group(1)))
            # ---- cycle 20 W5/W9: file sources, upload servers, inbox
            elif path.startswith(INGEST_PREFIXES):
                self._ingest_api("DELETE", path, query)
            elif re.fullmatch(r"/api/pq/jobs/[0-9a-f-]+", self.path):
                self._json(self.pq.delete(self.path.rsplit("/", 1)[-1]))
            # PQ comparison sets (cycle 20 W4)
            elif re.fullmatch(r"/api/pq/batches/[0-9a-f-]+", self.path):
                self._json(self.pq.delete_batch(self.path.rsplit("/", 1)[-1]))
            # ---- cycle 20 W6: PQ reports
            elif re.fullmatch(r"/api/pq/report-templates/[a-z0-9-]+", path):
                self._json(self.pq_reports.delete_template(path.rsplit("/", 1)[-1]))
            elif re.fullmatch(r"/api/pq/reports/[0-9a-f-]+", path):
                self._json(self.pq_reports.delete(path.rsplit("/", 1)[-1]))
            elif self.path == "/api/capture":
                self._json(self._delete_capture(self._request_json()["path"]))
            elif self.path == "/api/capture/trigger":
                self._json(
                    {
                        "trigger": self.manager.disarm_trigger(
                            self._request_json()["stream_id"]
                        )
                    }
                )
            elif self.path == "/api/database":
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
                    self._json(
                        self.manager.delete_stream_history(
                            stream_id, bool(data.get("reset_counters"))
                        )
                    )
                    return
                analysis_id = data.get("analysis_id") if scope == "analysis" else None
                if scope == "analysis" and (
                    type(analysis_id) is not int or analysis_id < 1
                ):
                    raise ValueError("select a valid analysis record")
                self._json(self.manager.store.clean_database(analysis_id))
            elif self.path.startswith("/api/streams/"):
                self._json(
                    {
                        "deleted": self.manager.delete_stream(
                            self.path.rsplit("/", 1)[-1]
                        )
                    }
                )
            else:
                self._json({"error": "not found"}, 404)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            self._json({"error": str(exc)}, 400)

    # ------------------------------------------------------------ cycle 20 W1/W3: library and tus
    def do_PUT(self) -> None:
        path, _ = self._query()
        try:
            if path == "/api/cache/settings":  # cycle 24: validated, stored in config.json, applied without restart
                self._json(self.cache.save_settings(self._request_json()))
                return
            if path == "/api/library/meta":
                data = self._request_json()  # read first: the connection stays usable after a refusal
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("send the metadata as application/json")
                self._json(self.library.put_meta(data))
            # PQ comparison sets (cycle 20 W4)
            elif re.fullmatch(r"/api/pq/batches/[0-9a-f-]+", path):
                self._json(self.pq.rename_batch(path.rsplit("/", 1)[-1], self._request_json()))
            # ---- cycle 20 W6: PQ reports
            elif re.fullmatch(r"/api/pq/report-templates/[a-z0-9-]+", path):
                self._json(self.pq_reports.save_template(self._request_json(), path.rsplit("/", 1)[-1]))
            elif re.fullmatch(r"/api/pq/reports/[0-9a-f-]+", path):
                self._json(self.pq_reports.pin(path.rsplit("/", 1)[-1], self._request_json()))
            # ---- cycle 20 W5/W9: file sources, upload servers, inbox
            elif path.startswith(INGEST_PREFIXES):
                self._ingest_api("PUT", path, {})
            else:
                self.close_connection = True
                self._json({"error": "not found"}, 404)
        except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, 400)

    def do_PATCH(self) -> None:
        path, _ = self._query()
        upload = TUS_UPLOAD_PATH.fullmatch(path)
        if not upload:
            self.close_connection = True
            self._json({"error": "not found"}, 404)
            return
        try:
            self._tus(lambda: self.tus.patch(self.rfile, self.headers, upload.group(1), self.connection.settimeout))
        finally:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass

    def do_OPTIONS(self) -> None:
        path, _ = self._query()
        if path == "/v1/uploads":
            self._tus(self.tus.options, check=False)
        else:
            self._json({"error": "not found"}, 404)

    # ------------------------------------------------------------ cycle 20 W5/W9: ingest, upload servers, inbox
    def _ingest_api(self, method: str, path: str, query: dict[str, str]) -> None:
        """/api/ingest/*, /api/upload-servers*, /api/inbox*: 404 unknown id, 409 clash/state, 400 refusal texts."""
        body: Any = {}
        if method in ("POST", "PUT") or (method == "DELETE" and int(self.headers.get("Content-Length", "0"))):
            body = self._request_json()  # read first: the connection stays usable after a refusal
        parts = [unquote(p) for p in path.strip("/").split("/")][1:]   # drop "api"
        try:
            result: Any
            status = 200
            if parts[0] == "ingest":
                result, status = self._ingest_route(method, parts[1:], query, body)
            elif parts[0] == "upload-servers":
                result, status = self._servers_route(method, parts[1:], body)
            elif parts == ["inbox"] and method == "GET":
                result = self.inbox.list()
            elif parts == ["inbox", "move"] and method == "POST":
                result = self.inbox.move(body)
            else:
                raise LookupError("not found")
            self._json(result, status)
        except (LookupError, KeyError) as exc:
            self._json({"error": str(exc.args[0]) if exc.args else "not found"}, 404)
        except (FileExistsError, Conflict) as exc:   # NameClash is a FileExistsError
            self._json({"error": str(exc)}, 409)
        except (ValueError, TypeError, OSError) as exc:
            self._json({"error": str(exc)}, 400)

    def _ingest_route(self, method: str, parts: list[str], query: dict[str, str], body: Any) -> tuple[Any, int]:
        ing = self.ingest
        if parts == ["capabilities"] and method == "GET":
            return ing.capabilities(), 200
        if parts == ["checksum"] and method == "POST":
            path, _ = self.library.resolve(body.get("path") if isinstance(body, dict) else None)
            return ing.checksum(path), 202
        if parts[:1] == ["sources"]:
            if len(parts) == 1:
                if method == "GET":
                    return ing.list_sources(), 200
                if method == "POST":
                    return ing.create_source(body), 201
            elif len(parts) == 2:
                if method == "GET":
                    return ing.public_source(ing.get_source(parts[1])), 200
                if method == "PUT":
                    return ing.update_source(parts[1], body), 200
                if method == "DELETE":
                    return ing.delete_source(parts[1]), 200
            elif len(parts) == 3:
                if parts[2] in ("enable", "disable") and method == "POST":
                    return ing.set_enabled(parts[1], parts[2] == "enable"), 200
                if parts[2] == "test" and method == "POST":
                    return ing.test_source(parts[1]), 200
                if parts[2] == "browse" and method == "GET":
                    return ing.browse(parts[1], query.get("path", ""), query.get("cursor") or 0), 200
        if parts[:1] == ["transfers"]:
            if len(parts) == 1:
                if method == "GET":
                    return ing.list_transfers(query.get("status", "")), 200
                if method == "POST":
                    return ing.create_transfers(body), 202
            elif len(parts) == 2:
                if method == "GET":
                    return ing.public_transfer(ing.get_transfer(parts[1])), 200
                if method == "DELETE":
                    return ing.delete_transfer(parts[1]), 200
            elif len(parts) == 3 and method == "POST" and parts[2] in ("retry", "pause", "resume", "rename"):
                return ing.action(parts[1], parts[2], body if isinstance(body, dict) else {}), 200
        raise LookupError("not found")

    def _servers_route(self, method: str, parts: list[str], body: Any) -> tuple[Any, int]:
        srv = self.upload_servers
        if not parts and method == "GET":
            result = srv.public()
            result["inbox"].update(used_bytes=self.inbox.used, closed=bool(self.inbox.closed),
                                   reason=self.inbox.closed or "")
            return result, 200
        if parts == ["accounts"] and method == "POST":
            return srv.create_account(body), 201
        if len(parts) == 2 and parts[0] == "accounts":
            if method == "PUT":
                return srv.update_account(parts[1], body), 200
            if method == "DELETE":
                return srv.delete_account(parts[1]), 200
        if parts == ["inbox"] and method == "PUT":
            return srv.put_inbox(body), 200
        if len(parts) == 1 and method == "PUT":
            return srv.put_server(parts[0], body)
        raise LookupError("not found")

    # ---- cycle 22: /api/reports* (streamscope/reporting/api.py, docs/cycle22-live-stream-reports.md 5.1)
    def _reports(self, method: str, path: str, query: dict[str, str]) -> None:
        from .reporting.api import ConflictError, NotFound

        try:
            body = None
            if method == "POST":
                # JSON-only forces a CORS preflight, so other sites cannot create, run or send reports.
                if self.headers.get_content_type() != "application/json":
                    self.close_connection = True
                    raise ValueError("send report requests as application/json")
                body = self._request_json()
                if not isinstance(body, dict):
                    raise ValueError("send a JSON object")
            status, kind, payload, headers = self.manager.reports.handle(method, path, query, body)
            if kind == "json":
                self._json(payload, status)
            else:
                self._send(payload, kind, status, headers)
        except NotFound as exc:
            self._json({"error": str(exc)}, 404)
        except ConflictError as exc:
            self._json({"error": str(exc)}, 409)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            self._json({"error": str(exc)}, 400)

    def _tus(self, call: Any, check: bool = True) -> None:
        """Run a tus operation and send its Reply; errors become tus replies (connection closed when the body is unread)."""
        try:
            if check and self.headers.get("Tus-Resumable") != TUS_VERSION:
                raise TusError(412, f"Tus-Resumable must be {TUS_VERSION}", {"Tus-Version": TUS_VERSION}, close=True)
            reply = call()
        except TusError as exc:
            reply = Reply(exc.status, exc.headers, {"error": exc.message}, exc.close)
        except (ValueError, OSError) as exc:
            reply = Reply(400, {}, {"error": str(exc)}, True)
        if reply.close:
            self.close_connection = True
        headers = {"Cache-Control": "no-store", "Tus-Resumable": TUS_VERSION, **reply.headers}
        if reply.body is None or self.command == "HEAD" or reply.status == 204:
            self.send_response(reply.status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            if reply.close:
                self.send_header("Connection", "close")
            self.end_headers()
            return
        if reply.close:
            headers["Connection"] = "close"
        self._send(json.dumps(reply.body, separators=(",", ":"), default=str).encode(), "application/json",
                   reply.status, headers)

    def _pq_snapshots(self, data: Any) -> Any:
        """Jobs keep the names of their files at submit time (design D9): fill `meta` from the library when the
        client did not send a snapshot."""
        if not isinstance(data, dict):
            return data
        sides = [data.get("reference"), *(data.get("outputs") or [] if isinstance(data.get("outputs"), list) else [])]
        for side in sides:
            if isinstance(side, dict) and "meta" not in side:
                snapshot = self.library.snapshot(side.get("path"))
                if snapshot:
                    side["meta"] = snapshot
        return data

    # ------------------------------------------------------------ alarms
    def _history_columns(self, path: str, query: dict[str, str]) -> None:
        """`?format=columns` of /series and /bitrates (history.py); without it the old answers are served unchanged."""
        series = path.endswith("/series")
        since, until = history_window(query, 3600 if series else 600)
        stream_id, step = path.split("/")[3], history.parse_step(query)
        if not series:
            self._json(self.manager.bitrate_columns(stream_id, since, until, step))
            return
        fields, step = history.parse_fields(query), history.step_for(self.manager.store, since, until, step)
        t0, count = history.grid(since, until, step)
        rows = self.manager.store.column_rows(stream_id, t0, t0 + count * step, step, fields)
        self._json(history.series_columns(rows, since, until, step, fields))

    def _alarm_report(self, kind: str, query: dict[str, str]) -> Any:
        now = time.time()
        until = float(query["until"]) if query.get("until") else now
        since = (
            float(query["since"])
            if query.get("since")
            else until - 60 * float(query.get("minutes", 15))
        )
        if since >= until:
            raise ValueError("time range is empty")
        split = lambda key: [item for item in (query.get(key) or "").split(",") if item]
        filters = {
            "since": since,
            "until": until,
            "stream_id": query.get("stream_id"),
            "stream_ids": split("stream_ids"),
            "code": query.get("code"),
            "priority": int(query["priority"]) if query.get("priority") else None,
            "pid": int(query["pid"]) if query.get("pid") else None,
            "codes": split("codes"),
            "priorities": [int(p) for p in split("priorities")],
        }
        store = self.manager.store
        if kind == "spans":
            step = history.choose_step(since, until, history.parse_step(query))
            report = history.spans_report(store.alarm_spans(filters), since, until, step)
            tr101290.annotate(report["rows"])
            return report
        if kind == "list":
            return tr101290.annotate(store.alarm_list(filters, min(int(query.get("limit", 2000)), 10000)))
        if kind == "summary":
            return {
                "since": since,
                "until": until,
                "rows": tr101290.annotate(store.alarm_summary(filters)),
            }
        nice = [
            1,
            5,
            10,
            15,
            30,
            60,
            120,
            300,
            600,
            900,
            1800,
            3600,
            7200,
            21600,
            43200,
            86400,
        ]
        target = (until - since) / int(query.get("buckets", 120))
        bucket = next((b for b in nice if b >= target), nice[-1])
        return {
            "since": since,
            "until": until,
            "bucket_s": bucket,
            "rows": tr101290.annotate(store.alarm_timeline(filters, bucket)),
        }

    # ------------------------------------------------------------ media
    def _pes_table(self, path: str, query: dict[str, str]) -> None:
        """Cycle 25: the decoded PES timing table (PTS/DTS/STC per PES) of one PID of a stored analysis."""
        try:
            pid = int(query["pid"], 0)
        except (KeyError, ValueError):
            self._json({"error": "pid must be an integer"}, 400)
            return
        item = self.manager.store.analysis(int(path.split("/")[3]))
        if not item:
            self._json({"error": "not found"}, 404)
            return
        try:
            self._json(pestable.table(item.get("result"), pid))
        except KeyError as exc:
            self._json({"error": exc.args[0]}, 404)
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)

    def _psi_export(self, path: str, query: dict[str, str]) -> None:
        item = self.manager.store.analysis(int(path.split("/")[3]))
        sections = ((item or {}).get("result") or {}).get("sections")
        if sections is None:
            raise ValueError(
                "no PSI/SI sections stored for this analysis; re-analyze the file"
            )
        number = lambda key: (
            int(query[key], 0) if query.get(key) not in (None, "") else None
        )
        chosen = psi_export.select(
            sections, number("pid"), number("table_id"), number("index")
        )
        if not chosen:
            raise ValueError("no sections match the filter")
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(item["path"]).stem)[:80]
        suffix = "".join(
            f"_{k}{query[k]}" for k in ("pid", "table_id", "index") if query.get(k)
        )
        if path.endswith(".bin"):
            body, kind, name = (
                psi_export.to_bin(chosen),
                "application/octet-stream",
                f"{stem}_psi{suffix}.bin",
            )
        else:
            if query.get("mode") == "generic":
                text = psi_export.to_generic_xml(chosen, Path(item["path"]).name)
            else:
                text, _ = psi_export.to_decoded_xml(chosen, Path(item["path"]).name)
            body, kind, name = (
                text.encode(),
                "application/xml",
                f"{stem}_psi{suffix}{'_generic' if query.get('mode') == 'generic' else ''}.xml",
            )
        self._send(
            body,
            kind,
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{name}"',
            },
        )

    def _frame(self, query: dict[str, str]) -> None:
        source = self._media(query.get("path"))
        index = self._index(source, query.get("stream"))
        if query.get("index") is not None and int(query["index"]) != index.get("version"):
            raise ValueError("Frame index revision changed; reload this video source before decoding")
        fmt = "jpg" if query.get("fmt") == "jpg" else "png"
        if query.get("n") in (None, "") and query.get("t") not in (None, ""):
            # A picture by presentation time (pts_time, s), e.g. a pair of a picture-quality comparison.
            t = float(query["t"])
            near = float(query["tm"]) if query.get("tm") not in (None, "") else None
            if not (math.isfinite(t) and (near is None or math.isfinite(near))):
                raise ValueError("t must be a number of seconds")
            n = media.frame_at_time(index, t, near)
        else:
            n = int(query["n"])
        field = query.get("field")
        if field not in (None, ""):
            if field not in ("0", "1"):
                raise ValueError("field must be 0 or 1")
            field = int(field)
        else:
            field = None
        width = query.get("w")
        if width not in (None, ""):
            width = int(width)
            if not 32 <= width <= 1920:
                raise ValueError("thumbnail width must be 32 to 1920 pixels")
            fmt = "jpg"
        else:
            width = None
        # Cache hits are served without a decode slot; new decodes take one inside the per-file lock.
        data, info = media.extract_frame(
            source,
            index,
            n,
            fmt,
            query.get("deint"),
            query.get("parity"),
            self.manager.cache_dir,
            field=field,
            window=1 if query.get("win") == "1" else None,
            slots=DECODE_SLOTS,
        )
        if width:
            data = media.thumbnail(data, width)
            info = {**info, "thumbnail_width": width}
        self._send(
            data,
            "image/jpeg" if fmt == "jpg" else "image/png",
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Frame-Info": json.dumps(info),
            },
        )

    def _metrics(self, query: dict[str, str]) -> None:
        a, b = self._media(query.get("a")), self._media(query.get("b"))
        a_index, b_index = self._index(a, query.get("as")), self._index(
            b, query.get("bs")
        )
        with DECODE_SLOTS:
            self._json(
                media.compare_metrics(
                    a,
                    a_index,
                    int(query["an"]),
                    b,
                    b_index,
                    int(query["bn"]),
                    query.get("deint"),
                    query.get("parity"),
                )
            )

    def _upload(self) -> None:
        name = Path(self.headers.get("X-Filename", "capture.ts")).name
        if name.startswith(".") or not name.lower().endswith(
            self.manager.MEDIA_EXTENSIONS
        ):
            raise ValueError("unsupported capture file name")
        remaining = int(self.headers.get("Content-Length", "0"))
        if remaining <= 0 or remaining > int(
            self.manager.settings.get("max_upload_bytes", MAX_UPLOAD_BYTES)
        ):
            raise ValueError("invalid upload size")
        # Headers are Latin-1 only, so the browser sends the details URL-encoded.
        meta = clean_capture_meta(
            {
                key: unquote(self.headers.get(f"X-Capture-{key.title()}", ""))
                for key in ("title", "reference", "description")
            }
        )
        self.manager.upload_dir.mkdir(parents=True, exist_ok=True)
        target = self.manager.upload_dir / name
        temporary = target.with_name(f".{name}.part")
        with temporary.open("wb") as handle:
            while remaining:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    raise ValueError("upload interrupted")
                handle.write(chunk)
                remaining -= len(chunk)
        temporary.replace(target)
        target = target.resolve()
        self.manager.store.set_capture_meta(
            str(target), **meta, source="Uploaded file"
        )
        self._json(
            {"path": str(target), "analysis_id": self.manager.analyze_async(target)},
            201,
        )

    # ---- cycle 20 W6: PQ report download
    def _pq_report_download(self, report_id: str, query: dict[str, str]) -> None:
        fmt = query.get("format", "html")
        try:
            file, item = self.pq_reports.file(report_id, fmt)
        except FileNotFoundError as exc:
            self._json({"error": str(exc)}, 404)
            return
        inline = query.get("inline") == "1" and fmt == "html"
        self._send(file.read_bytes(), item["mime"], headers={
            "Content-Disposition": ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(item["name"], safe=""),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            # reports are self-contained: no script, no outbound request even when opened inline
            "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'"})

    def _serve_file(
        self, path: Path, content_type: str, download: bool = False
    ) -> None:
        try:
            handle = path.open("rb")  # open once: no is_file-then-open race with a cleaner (cycle 24 W0)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            self._json({"error": "not ready"}, 404)
            return
        self._serve_handle(handle, path.name, content_type, download)

    def _serve_handle(self, handle: Any, name: str, content_type: str, download: bool = False) -> None:
        with handle:
            self._serve_open(handle, name, content_type, download)

    def _serve_open(self, handle: Any, name: str, content_type: str, download: bool) -> None:
        size = os.fstat(handle.fileno()).st_size
        start, end = 0, size - 1
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
            else:
                start = max(size - int(match.group(2)), 0)
            if start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        partial = bool(match and (match.group(1) or match.group(2)))
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        if download:
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''" + quote(name, safe=""),
            )
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "private, max-age=3600")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        handle.seek(start)
        remaining = end - start + 1
        try:
            while remaining:
                chunk = handle.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _static(self, path: str) -> None:
        relative = "index.html" if path == "/" else path.lstrip("/")
        if ".." in Path(relative).parts:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            body = self.static_root.joinpath(relative).read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        suffix = Path(relative).suffix.lower()
        content_type = STATIC_TYPES.get(suffix) or mimetypes.guess_type(relative)[0] or "application/octet-stream"
        # Icons and the manifest are not fingerprinted: a day of caching; code and pages stay uncached as before.
        headers = {"Cache-Control": "public, max-age=86400"} if suffix in STATIC_CACHED else None
        self._send(body, content_type, headers=headers)


class GroupApiHandler(ApiHandler):
    """Cycle 30: multi-stream capture routes in front of ApiHandler.

    A request without `companions` / `group_id` goes to the unchanged ApiHandler method with its body replayed, so single
    captures answer byte for byte as before (and the identity-pinned ApiHandler methods stay untouched).
    """

    GROUP_PATHS = ("/api/capture", "/api/capture/stop", "/api/capture/trigger")

    def _replay(self, method) -> None:
        body, self.rfile = self._group_body, io.BytesIO(self._group_body)
        method()

    def _group_request(self, path: str, allowed: tuple[str, ...]) -> dict | None:
        """The JSON body when this is a group request on one of the routes, else None (the body is kept for the replay)."""
        if path not in allowed:
            return None
        length = int(self.headers.get("Content-Length", "0"))
        if length > 1 << 20:
            raise ValueError("request body too large")
        self._group_body = self.rfile.read(length) if length else b""
        data = json.loads(self._group_body or b"{}")
        return data if isinstance(data, dict) else {}

    def _healthz(self) -> None:
        """Cycle 31 C1: cheap liveness for the container healthcheck: one `SELECT 1` on the store, no psutil, no disk scan."""
        try:
            store = self.manager.store
            if not store.lock.acquire(timeout=2):
                raise TimeoutError("store busy")
            try:
                store.db.execute("SELECT 1").fetchone()
            finally:
                store.lock.release()
            self._json({"status": "ok", "version": metadata_version("streamscope"),
                        "deployment": os.environ.get("STREAMSCOPE_DEPLOYMENT", "native")}, headers={"Cache-Control": "no-store"})
        except Exception as exc:  # noqa: BLE001 - any failure means unhealthy
            self._json({"status": "unavailable", "error": str(exc)}, 503, headers={"Cache-Control": "no-store"})

    def do_GET(self) -> None:
        path = self._query()[0]
        if path == "/api/healthz":
            self._healthz()
        elif path == "/api/capture/capabilities":
            self._json(self.manager.capture_capabilities())
        else:
            super().do_GET()

    do_HEAD = do_GET

    def do_POST(self) -> None:
        path, _ = self._query()
        try:
            data = self._group_request(path, self.GROUP_PATHS)
            if data is None:
                return super().do_POST()
            if path == "/api/capture" and data.get("companions"):
                if not isinstance(data["companions"], list):
                    raise ValueError("companions must be a list")
                if data.get("mode", "buffer") == "record":
                    self._json(self.manager.start_capture_group(data), 202)
                else:
                    self._json(self.manager.capture_group_buffer(data), 201)
            elif path == "/api/capture/stop" and data.get("group_id"):
                self._json(self.manager.stop_capture_group(str(data["group_id"])))
            elif path == "/api/capture/trigger" and data.get("companions"):
                if not isinstance(data["companions"], list):
                    raise ValueError("companions must be a list")
                self._json(self.manager.arm_group_trigger(data), 201)
            else:
                self._replay(super().do_POST)
        except NoSuchGroup as exc:
            self._json({"error": str(exc)}, 404)
        except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, 400)

    def do_DELETE(self) -> None:
        try:
            data = self._group_request(self.path, ("/api/capture/trigger",))
            if data is not None and data.get("group_id"):
                self._json(self.manager.disarm_group_trigger(str(data["group_id"])))
            elif data is not None:
                self._replay(super().do_DELETE)
            else:
                super().do_DELETE()
        except NoSuchGroup as exc:
            self._json({"error": str(exc)}, 404)
        except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, 400)


class ExtApiHandler(api_ext.ExtRoutes, GroupApiHandler):
    """The handler the server runs: the routes of api_ext in front of GroupApiHandler."""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="StreamInsight MPEG-TS monitoring service"
    )
    parser.add_argument("--config", default="/etc/streamscope/config.json")
    args = parser.parse_args()
    manager = MonitorManager(args.config)
    manager.start()
    ApiHandler.manager = manager
    ApiHandler.proxies = media.ProxyManager(manager.cache_dir)
    ApiHandler.jobs = MediaJobs(manager.cache_dir)
    pq_dir = Path(manager.settings.get("pq_dir") or Path(manager.settings["database"]).parent / "pq")
    library_roots = LibraryRoots(manager, pq_dir)
    library_roots.ensure()  # pq/references, pq/outputs, pq/inbox/{references,encodes,other}
    ApiHandler.pq = PqJobs(manager.cache_dir, {"PQ references": pq_dir / "references",
                                               "PQ outputs": pq_dir / "outputs", "PQ inbox": pq_dir / "inbox",
                                               "Captures": manager.capture_dir, "Uploads": manager.upload_dir},
                           manager.settings.get("pq_threads"))
    ApiHandler.library = Library(manager, library_roots)
    ApiHandler.pq_reports = PqReports(pq_dir, ApiHandler.pq, ApiHandler.library.meta, manager.cache_dir,
                                      int(manager.settings.get("pq_reports_max_bytes") or 5 << 30),
                                      tz=manager.settings.get("report_timezone") or "UTC")
    ApiHandler.library.in_use.append(pq_in_use(ApiHandler.pq))
    ApiHandler.cache = MediaCache(manager, ApiHandler.pq, ApiHandler.jobs)  # cycle 24: catalog + cleaner
    ApiHandler.cache.start()
    ApiHandler.tus = ContentCheckedUploads(manager, library_roots, manager.analyze_async)
    ApiHandler.tus.start()
    # cycle 20 W5/W9: remote file sources (client), upload servers (desired state + FTP child), inbox watcher
    data_dir = Path(manager.settings["database"]).parent
    ApiHandler.ingest = IngestManager(
        manager.settings, manager.store, ApiHandler.tus.targets, ApiHandler.tus.staging, data_dir, manager.cache_dir,
        ApiHandler.tus.checksums,
        on_roots=lambda roots: apply_inplace_roots(library_roots, ApiHandler.pq, manager, roots))
    ApiHandler.inbox = InboxWatcher(
        library_roots.inbox, library_roots, manager.store, ApiHandler.tus.checksums,
        settings=lambda: ApiHandler.upload_servers.desired["inbox_settings"],
        on_closed=lambda reason: ApiHandler.upload_servers.set_closed(reason),
        account_for=lambda name: ApiHandler.upload_servers.account_for(name),
        relocate=ApiHandler.pq.relocate, moved_file=data_dir / "inbox-moved.json")
    ApiHandler.pq.moved = ApiHandler.inbox.moved_path
    ApiHandler.upload_servers = UploadServers(manager.settings, library_roots.inbox, data_dir,
                                              manager.config_path.parent, on_received=ApiHandler.inbox.ftp_received)
    ApiHandler.inbox.start()
    server = ThreadingHTTPServer(
        (
            manager.settings.get("http_bind", "0.0.0.0"),
            int(manager.settings.get("http_port", 8098)),
        ),
        ExtApiHandler,
    )
    server.daemon_threads = True
    share_server = share.start(manager)              # 2.5.0: the read-only page, only when a share port is configured
    stop_incidents = incident_api.start(manager)     # 2.7.0: opens and closes incidents
    scte35_watch.start(manager)                      # 2.7.0: ad marker supervision
    stop = threading.Event()

    def shutdown(*_: object) -> None:
        if not stop.is_set():
            stop.set()
            stop_incidents()                         # before the channels start to stop
            manager.begin_shutdown()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    print(
        f"StreamInsight listening on http://{server.server_address[0]}:{server.server_address[1]}"
    )
    try:
        server.serve_forever()
    finally:
        share.stop(share_server)
        stop_incidents()
        ApiHandler.inbox.stop()
        ApiHandler.upload_servers.stop()
        ApiHandler.ingest.stop()
        ApiHandler.tus.stop()
        ApiHandler.pq.stop()
        ApiHandler.pq_reports.stop()
        ApiHandler.cache.stop()
        manager.stop()
        manager.store.prune()
        server.server_close()


if __name__ == "__main__":
    main()
