"""Everything that talks HTTP to other services: legacy-core (importer, metadata write-through, delete delegation), the
gateway's /api/analyze and the in-use checkers. Plain http.client, one short connection per call.

Bridge until cycle 12 (docs/design/cycle5-media-catalog.md 2.4): the catalog never reads legacy-core's SQLite; it polls legacy's own
GET /api/files and writes its own metadata changes through to POST /api/capture/meta (best effort, retried 1/5/30 s).
1.2.0 (cycle 20 W1c): legacy-core >= 0.16.0 lists the extended metadata (`role` in its `meta` objects, detected per importer
run); then the importer copies the extended columns too and the write-through uses PUT /api/library/meta with every editable
field. Against an older legacy-core both keep the 1.1.0 behaviour.
"""
from __future__ import annotations

import heapq
import http.client
import json
import threading
import time
from typing import Any
from urllib.parse import quote, urlsplit

from .log import log

RETRY_BACKOFF_S = (1.0, 5.0, 30.0)


class Counters:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, int] = {}

    def add(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._values[name] = self._values.get(name, 0) + n

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._values)


class Unavailable(OSError):
    """The other service did not answer (connect, timeout, reset)."""


def http_call(base_url: str, method: str, path: str, body: Any = None, connect_s: float = 2.0, read_s: float = 15.0,
              headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """One request, one connection. Returns (status, body bytes). Raises Unavailable on network errors."""
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", ""):
        raise Unavailable(f"unsupported scheme in {base_url!r}")
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    prefix = parts.path.rstrip("/")
    try:
        conn = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=connect_s)
        try:
            conn.connect()
            conn.sock.settimeout(read_s)
            conn.request(method, prefix + path, body=data, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()
    except (OSError, http.client.HTTPException) as exc:
        raise Unavailable(str(exc) or exc.__class__.__name__) from exc


def json_or_none(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


class LegacyClient:
    def __init__(self, base_url: str, connect_s: float = 2.0, read_s: float = 15.0) -> None:
        self.base_url, self.connect_s, self.read_s = base_url, connect_s, read_s
        self.extended: bool | None = None       # legacy-core >= 0.16.0 (extended metadata); None until an import saw rows

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def files(self, read_s: float | None = None) -> dict[str, Any]:
        status, raw = http_call(self.base_url, "GET", "/api/files", connect_s=self.connect_s, read_s=read_s or self.read_s)
        doc = json_or_none(raw)
        if status != 200 or not isinstance(doc, dict) or not isinstance(doc.get("files"), list):
            raise Unavailable(f"legacy-core /api/files answered {status}")
        return doc

    def post_meta(self, path: str, title: str, reference: str, description: str) -> None:
        status, raw = http_call(self.base_url, "POST", "/api/capture/meta",
                                {"path": path, "title": title, "reference": reference, "description": description},
                                self.connect_s, self.read_s)
        if status != 200:
            raise Unavailable(f"legacy-core /api/capture/meta answered {status}")

    def put_library_meta(self, path: str, fields: dict[str, Any]) -> bool:
        """PUT /api/library/meta (legacy-core >= 0.16.0). False when legacy-core does not have the route (404)."""
        status, raw = http_call(self.base_url, "PUT", "/api/library/meta", {"path": path, **fields}, self.connect_s, self.read_s)
        if status == 404:
            return False
        if status != 200:
            raise Unavailable(f"legacy-core /api/library/meta answered {status}: {raw[:200]!r}")
        return True

    def write_meta(self, path: str, fields: dict[str, Any]) -> None:
        """Write-through of one catalog row: every editable field to a new legacy-core, the three texts to an old one."""
        if self.extended and self.put_library_meta(path, fields):
            return
        if self.extended:
            self.extended = False                     # rolled back to an older legacy-core
        self.post_meta(path, fields.get("title", ""), fields.get("reference", ""), fields.get("description", ""))

    def delete_capture(self, path: str) -> tuple[int, bytes]:
        return http_call(self.base_url, "DELETE", "/api/capture", {"path": path}, self.connect_s, 10.0)


class InUseChecker:
    """`GET <url>/v1/in-use?path=` -> {"in_use": bool, "reason": str}. Contract: api/openapi.yaml."""

    def __init__(self, urls: tuple[str, ...] | list[str], timeout_s: float = 2.0) -> None:
        self.urls, self.timeout_s = list(urls), timeout_s

    def check(self, path: str) -> tuple[bool, str, str]:
        """(in_use, reason, host of the checker that said so). Raises Unavailable(host) if a checker does not answer."""
        for url in self.urls:
            host = urlsplit(url).hostname or url
            try:
                status, raw = http_call(url, "GET", "/v1/in-use?path=" + quote(path, safe=""), connect_s=self.timeout_s,
                                        read_s=self.timeout_s)
            except Unavailable as exc:
                raise Unavailable(host) from exc
            doc = json_or_none(raw)
            if status != 200 or not isinstance(doc, dict) or "in_use" not in doc:
                raise Unavailable(host)
            if doc["in_use"]:
                return True, str(doc.get("reason") or "the file is in use"), host
        return False, "", ""


class Analyzer:
    """`analyze_async` of the duck-typed manager: POST /api/analyze through the gateway."""

    def __init__(self, url: str, timeout_s: float = 10.0) -> None:
        self.url, self.timeout_s = url, timeout_s

    def start(self, path: str) -> int | None:
        if not self.url:
            return None
        parts = urlsplit(self.url)
        base = f"{parts.scheme}://{parts.netloc}"
        try:
            status, raw = http_call(base, "POST", parts.path or "/api/analyze", {"path": path}, 2.0, self.timeout_s)
        except Unavailable as exc:
            log("analyze.unavailable", level="warning", error=str(exc)[:200])
            raise OSError("analysis service unavailable") from exc
        doc = json_or_none(raw)
        if status == 202 and isinstance(doc, dict):
            return doc.get("analysis_id")
        if status == 400 and isinstance(doc, dict) and doc.get("error"):
            raise ValueError(str(doc["error"]))
        raise OSError("analysis service unavailable")


class Importer:
    """Polls legacy-core's GET /api/files and upserts the metadata of files that exist (design 2.4)."""

    ON_DEMAND_MIN_GAP_S = 1.0
    ON_DEMAND_BACKOFF_S = 10.0

    def __init__(self, store: Any, legacy: LegacyClient, interval_s: float, counters: Counters) -> None:
        self.store, self.legacy, self.interval_s, self.counters = store, legacy, interval_s, counters
        self.last_ok = 0.0                      # start time of the last successful import (this pod)
        self._last_try = -1e9                   # time.monotonic() may start near 0 (macOS): never rely on 0.0 meaning 'long ago'
        self._backoff_until = 0.0
        self._run = threading.Lock()
        self.halt = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.interval_s > 0 and self.legacy.enabled

    def import_once(self, read_s: float | None = None) -> int | None:
        """One import. None when another import of this pod is running or on failure; else the number of rows changed."""
        if not self._run.acquire(blocking=False):
            return None
        started = time.time()
        self._last_try = time.monotonic()
        try:
            doc = self.legacy.files(read_s)
            rows = [f["meta"] for f in doc["files"] if isinstance(f, dict) and isinstance(f.get("meta"), dict) and f["meta"].get("path")]
            if rows:
                self.legacy.extended = any("role" in row for row in rows)      # feature detection, per run
            changed = self.store.import_meta(rows)
            self.last_ok = started
            self._backoff_until = 0.0
            self.counters.add("import_ok")
            try:
                self.store.record_sync(started, started, len(rows))
            except Exception:
                pass
            return changed
        except Exception as exc:                # never fails a request: logged and counted
            self.counters.add("import_fail")
            self._backoff_until = time.monotonic() + self.ON_DEMAND_BACKOFF_S      # a dead legacy-core must not slow every listing
            log("import.failed", level="warning", error=str(exc).strip()[:300])
            return None
        finally:
            self._run.release()

    def due_on_demand(self, newest_mtime: float) -> bool:
        """A listed file is newer than the last import (a fresh recording with a title): import before answering."""
        now = time.monotonic()
        return (self.enabled and newest_mtime > self.last_ok and now >= self._backoff_until
                and now - self._last_try >= self.ON_DEMAND_MIN_GAP_S)

    def tick(self) -> None:
        with self.store.advisory("media-catalog:import") as got:
            if got:
                self.import_once()

    def run(self) -> None:
        while not self.halt.wait(self.interval_s):
            try:
                self.tick()
            except Exception as exc:
                log("import.error", level="error", error=str(exc).strip()[:300])

    def start(self) -> None:
        if self.enabled:
            self.thread = threading.Thread(target=self.run, name="importer", daemon=True)
            self.thread.start()


class WriteThrough:
    """Background queue: catalog metadata writes -> legacy-core (LegacyClient.write_meta), retried 1/5/30 s, then dropped.
    An item is (path, editable fields of the stored row)."""

    def __init__(self, legacy: LegacyClient, counters: Counters, backoff: tuple[float, ...] = RETRY_BACKOFF_S,
                 max_queue: int = 1000) -> None:
        self.legacy, self.counters, self.backoff, self.max_queue = legacy, counters, backoff, max_queue
        self._heap: list[tuple[float, int, int, tuple[str, dict[str, Any]]]] = []
        self._seq = 0
        self._cond = threading.Condition()
        self.halt = False
        self.thread: threading.Thread | None = None

    def submit(self, path: str, fields: dict[str, Any]) -> None:
        if not self.legacy.enabled:
            return
        with self._cond:
            if len(self._heap) >= self.max_queue:
                self.counters.add("writethrough_fail")
                return
            self._seq += 1
            heapq.heappush(self._heap, (time.monotonic(), self._seq, 0, (path, dict(fields))))
            self._cond.notify()

    def pending(self) -> int:
        with self._cond:
            return len(self._heap)

    def step(self, wait_s: float = 0.0) -> bool:
        """Send the next due item. Returns False when nothing was due."""
        with self._cond:
            if not self._heap or self._heap[0][0] > time.monotonic():
                if wait_s:
                    self._cond.wait(wait_s)
                if not self._heap or self._heap[0][0] > time.monotonic():
                    return False
            due, seq, attempt, item = heapq.heappop(self._heap)
        try:
            self.legacy.write_meta(*item)
            self.counters.add("writethrough_ok")
        except Exception as exc:
            if attempt < len(self.backoff):
                with self._cond:
                    heapq.heappush(self._heap, (time.monotonic() + self.backoff[attempt], seq, attempt + 1, item))
            else:
                self.counters.add("writethrough_fail")
                log("writethrough.failed", level="warning", path=item[0], error=str(exc).strip()[:200])
        return True

    def run(self) -> None:
        while not self.halt:
            try:
                self.step(wait_s=0.5)
            except Exception as exc:
                log("writethrough.error", level="error", error=str(exc).strip()[:300])

    def start(self) -> None:
        if self.legacy.enabled:
            self.thread = threading.Thread(target=self.run, name="writethrough", daemon=True)
            self.thread.start()
