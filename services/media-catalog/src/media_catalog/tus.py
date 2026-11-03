"""Resumable uploads: tus 1.0.0 (core + creation + expiration + termination), design docs/cycle5-media-catalog.md 2.6.

State: PostgreSQL `uploads` (session, lease, status). Data: `<staging>/<uuid>.part` on the same NFS export as `uploads/`, so
finishing is one atomic rename. The authoritative offset is `os.fstat` of a freshly opened part file, never the database:
a hard-killed pod leaves the bytes the kernel flushed, and the next HEAD reports exactly those.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from email.utils import formatdate
from pathlib import Path
from typing import Any

from .adapters import UPLOADED_SOURCE, Catalog, clean_capture_meta
from .config import Config
from .log import log
from .writeback import SYNC_EVERY, Flusher, flush_and_drop

TUS_VERSION = "1.0.0"
TUS_EXTENSIONS = "creation,expiration,termination"
OFFSET_CT = "application/offset+octet-stream"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CHUNK = 1 << 20
LEASE_RENEW_S = 5.0


class TusError(Exception):
    def __init__(self, status: int, message: str, headers: dict[str, str] | None = None, close: bool = False) -> None:
        super().__init__(message)
        self.status, self.message, self.headers, self.close = status, message, headers or {}, close


@dataclass
class Reply:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None            # JSON-serialisable or None
    close: bool = False


def http_date(ts: float) -> str:
    return formatdate(ts, usegmt=True)


def parse_metadata(value: str | None) -> dict[str, str]:
    """`Upload-Metadata: key b64value, key2 b64value2` (a key without value gives an empty string)."""
    out: dict[str, str] = {}
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        key, _, raw = item.partition(" ")
        if not key or key in out:
            raise ValueError("invalid Upload-Metadata")
        try:
            out[key] = base64.b64decode(raw.strip(), validate=True).decode("utf-8") if raw.strip() else ""
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ValueError("invalid Upload-Metadata") from exc
    return out


class Throttle:
    """Per-pod write pacing (CAT_UPLOAD_WRITE_MBPS, megabytes per second; 0 = off)."""

    def __init__(self, mb_per_s: float) -> None:
        self.rate = mb_per_s * 1_000_000
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self, nbytes: int) -> None:
        if self.rate <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + nbytes / self.rate
            delay = start - now
        if delay > 0:
            time.sleep(delay)


class TusService:
    def __init__(self, cfg: Config, store: Any, catalog: Catalog, abort: threading.Event | None = None) -> None:
        self.cfg, self.store, self.catalog = cfg, store, catalog
        self.abort = abort or threading.Event()          # set when the SIGTERM drain time is over
        self.throttle = Throttle(cfg.upload_write_mbps)

    # ------------------------------------------------------------------ helpers
    def part_path(self, upload_id: str) -> Path:
        return self.cfg.staging_path / f"{upload_id}.part"

    def _unlink_part(self, upload_id: str) -> None:
        try:
            self.part_path(upload_id).unlink()
        except FileNotFoundError:
            pass

    def _expires_header(self, row: dict[str, Any]) -> str:
        return http_date(row["expires"].timestamp())

    def part_size(self, upload_id: str) -> int:
        """Authoritative offset: fstat of a freshly opened file (NFS close-to-open revalidates attributes on open)."""
        with open(self.part_path(upload_id), "rb") as handle:
            return os.fstat(handle.fileno()).st_size

    def load(self, upload_id: str) -> dict[str, Any]:
        """The row, or 404 (unknown / not a UUID) or 410 (expired, terminated, failed)."""
        if not UUID_RE.fullmatch(upload_id or ""):
            raise TusError(404, "upload not found")
        row = self.store.get_upload(upload_id)
        if row is None:
            raise TusError(404, "upload not found")
        if row["status"] == "receiving" and row["expired"]:
            self.store.terminate(upload_id, "expired")
            self._unlink_part(upload_id)
            raise TusError(410, "upload expired")
        if row["status"] in ("terminated", "failed"):
            raise TusError(410, "upload " + row["status"] + (": " + row["error"] if row.get("error") else ""))
        return row

    def offset_of(self, row: dict[str, Any]) -> int:
        if row["status"] in ("stored", "complete"):
            return row["length"]
        try:
            return self.part_size(row["id"])
        except FileNotFoundError:
            self.store.set_failed(row["id"], "staging file is missing")
            raise TusError(410, "upload failed: staging file is missing")

    # ------------------------------------------------------------------ OPTIONS / POST (creation)
    def options(self) -> Reply:
        return Reply(204, {"Tus-Version": TUS_VERSION, "Tus-Extension": TUS_EXTENSIONS,
                           "Tus-Max-Size": str(self.cfg.max_upload_bytes)})

    def create(self, headers: Any) -> Reply:
        if headers.get("Upload-Defer-Length") is not None:
            raise TusError(400, "Upload-Defer-Length is not supported")
        try:
            meta = parse_metadata(headers.get("Upload-Metadata"))
        except ValueError as exc:
            raise TusError(400, str(exc))
        name = Path(meta.get("filename", "capture.ts")).name              # _upload's rules, verbatim
        if name.startswith(".") or not name.lower().endswith(self.catalog.MEDIA_EXTENSIONS):
            raise TusError(400, "unsupported capture file name")
        try:
            length = int(headers.get("Upload-Length", ""))
        except ValueError:
            raise TusError(400, "invalid upload size")
        if length <= 0:
            raise TusError(400, "invalid upload size")
        if length > self.cfg.max_upload_bytes:
            raise TusError(413, "invalid upload size", {"Tus-Max-Size": str(self.cfg.max_upload_bytes)})
        try:
            clean = clean_capture_meta({k: meta.get(k, "") for k in ("title", "reference", "description")})
        except ValueError as exc:
            raise TusError(400, str(exc))
        analyze = meta.get("analyze", "true").strip().lower() not in ("false", "0", "no")
        upload_id = str(uuid.uuid4())
        self.cfg.staging_path.mkdir(parents=True, exist_ok=True)
        with open(self.part_path(upload_id), "xb"):
            pass
        try:
            row = self.store.create_upload(upload_id, name, length, {**clean, "analyze": analyze}, self.cfg.upload_expiry_s)
        except Exception:
            self._unlink_part(upload_id)
            raise
        return Reply(201, {"Location": f"/v1/uploads/{upload_id}", "Upload-Expires": self._expires_header(row)},
                     {"id": upload_id, "filename": name, "length": length})

    # ------------------------------------------------------------------ HEAD / GET
    def head(self, upload_id: str) -> Reply:
        row = self.load(upload_id)
        offset = self.offset_of(row)
        if row["status"] == "receiving" and offset == row["length"]:
            # All bytes are there but nobody finished (the pod died after the last fsync): finish it now.
            self.finalise_if_ready(row)
            row = self.load(upload_id)
            offset = self.offset_of(row)
        return Reply(200, {"Upload-Offset": str(offset), "Upload-Length": str(row["length"]),
                           "Upload-Expires": self._expires_header(row), "Cache-Control": "no-store"})

    def info(self, upload_id: str) -> dict[str, Any]:
        row = self.load(upload_id)
        result = row.get("result") or {}
        return {"id": row["id"], "filename": row["filename"], "length": row["length"], "offset": self.offset_of(row),
                "status": row["status"], "path": row.get("target") if row["status"] in ("stored", "complete") else None,
                "analysis_id": result.get("analysis_id"), "error": row.get("error"),
                "expires": self._expires_header(row)}

    # ------------------------------------------------------------------ DELETE (termination)
    def terminate(self, upload_id: str) -> Reply:
        row = self.load(upload_id)
        if row["status"] == "receiving":
            self.store.terminate(upload_id, "terminated by client")
            self._unlink_part(upload_id)
        return Reply(204)

    # ------------------------------------------------------------------ PATCH
    def patch(self, rfile: Any, headers: Any, upload_id: str, set_timeout: Any = None) -> Reply:
        row = self.load(upload_id)
        if not (headers.get("Content-Type") or "").lower().startswith(OFFSET_CT):
            raise TusError(415, f"Content-Type must be {OFFSET_CT}", close=True)
        try:
            request_offset = int(headers.get("Upload-Offset", ""))
        except ValueError:
            raise TusError(400, "invalid Upload-Offset", close=True)
        if request_offset < 0:
            raise TusError(400, "invalid Upload-Offset", close=True)
        raw_length = headers.get("Content-Length")
        if raw_length is None:
            raise TusError(411, "Content-Length is required", close=True)
        try:
            content_length = int(raw_length)
        except ValueError:
            raise TusError(400, "invalid Content-Length", close=True)
        if content_length < 0:
            raise TusError(400, "invalid Content-Length", close=True)
        if row["status"] != "receiving":                      # stored / complete: nothing more to append
            if request_offset == row["length"] and content_length == 0:
                return Reply(204, {"Upload-Offset": str(row["length"])})
            raise TusError(409, "upload is complete", {"Upload-Offset": str(row["length"])}, close=True)
        if request_offset + content_length > row["length"]:
            raise TusError(413, "body exceeds the declared Upload-Length", close=True)

        token = f"{self.cfg.pod_name}:{uuid.uuid4().hex}"
        if not self.store.lease(upload_id, token, self.cfg.lease_s):
            raise TusError(423, "upload is being written by another request", {"Retry-After": "5"}, close=True)
        try:
            return self._write(rfile, row, token, request_offset, content_length, set_timeout)
        except BaseException:
            try:
                self.store.release_lease(upload_id, token)
            except Exception:
                pass
            raise

    def _write(self, rfile: Any, row: dict[str, Any], token: str, request_offset: int, content_length: int,
               set_timeout: Any) -> Reply:
        upload_id, length = row["id"], row["length"]
        try:
            handle = open(self.part_path(upload_id), "r+b")
        except FileNotFoundError:
            self.store.set_failed(upload_id, "staging file is missing")
            raise TusError(410, "upload failed: staging file is missing", close=True)
        lost = False
        with handle:
            size = os.fstat(handle.fileno()).st_size
            if request_offset != size:
                self.store.release_lease(upload_id, token)
                raise TusError(409, "Upload-Offset does not match the stored offset", {"Upload-Offset": str(size)}, close=True)
            handle.seek(request_offset)
            if set_timeout:
                set_timeout(max(1.0, self.cfg.lease_s * 0.5))     # a stalled client gives the lease back before it expires
            remaining, last_renew, unsynced, flusher = content_length, time.monotonic(), 0, Flusher()
            try:
                while remaining and not self.abort.is_set():
                    try:
                        chunk = rfile.read(min(remaining, CHUNK))
                    except OSError:                              # client gone or stalled: keep what we have
                        break
                    if not chunk:
                        break
                    handle.write(chunk)
                    remaining -= len(chunk)
                    unsynced += len(chunk)
                    if unsynced >= SYNC_EVERY:                    # bound the page cache charged to the cgroup (see writeback.py)
                        handle.flush()
                        flusher.kick(self.part_path(upload_id))
                        unsynced = 0
                    self.throttle.wait(len(chunk))
                    if time.monotonic() - last_renew >= LEASE_RENEW_S:
                        if not self.store.renew_lease(upload_id, token, self.cfg.lease_s):
                            lost = True
                            break
                        last_renew = time.monotonic()
                handle.flush()
                flusher.wait()
                flush_and_drop(handle.fileno())                   # the last NFS COMMIT
                stored = os.fstat(handle.fileno()).st_size
            except OSError as exc:
                self.store.release_lease(upload_id, token)
                log("tus.write_error", level="error", id=upload_id, error=str(exc)[:200])
                raise TusError(500, f"upload write failed: {exc}", close=True)
        if lost or not self.store.commit_offset(upload_id, token, stored, self.cfg.upload_expiry_s):
            raise TusError(423, "the upload lease was lost", {"Retry-After": "5", "Upload-Offset": str(stored)}, close=True)
        close = remaining > 0
        headers = {"Upload-Offset": str(stored)}
        if stored == length:
            result = self.finalise(self.store.get_upload(upload_id))
            headers["Upload-Offset"] = str(length)
            if result.get("path"):
                headers["X-SI-Path"] = result["path"]
            if result.get("analysis_id") is not None:
                headers["X-SI-Analysis-Id"] = str(result["analysis_id"])
        row = self.store.get_upload(upload_id)
        headers["Upload-Expires"] = self._expires_header(row)
        return Reply(204, headers, close=close)

    # ------------------------------------------------------------------ finishing
    def finalise_if_ready(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """Finish a receiving row whose file is complete, unless someone holds the lease."""
        token = f"{self.cfg.pod_name}:fin:{uuid.uuid4().hex}"
        if not self.store.lease(row["id"], token, self.cfg.lease_s):
            return None
        try:
            return self.finalise(row)
        except Exception:
            self.store.release_lease(row["id"], token)
            raise

    def finalise(self, row: dict[str, Any]) -> dict[str, Any]:
        """Idempotent: stored -> rename into uploads/ -> metadata -> analysis -> complete. Returns {path, analysis_id}."""
        upload_id = row["id"]
        current = self.store.get_upload(upload_id)
        if current is None:
            raise TusError(404, "upload not found")
        if current["status"] == "complete":
            return current["result"] or {}
        if current["status"] not in ("receiving", "stored"):
            raise TusError(410, "upload " + current["status"])
        part = self.part_path(upload_id)
        upload_dir = self.catalog.upload_dir
        target = upload_dir / current["filename"]
        if not self.store.set_stored(upload_id, str(target), current["length"]):
            raise TusError(410, "upload ended")
        upload_dir.mkdir(parents=True, exist_ok=True)
        if part.exists():
            os.replace(part, target)                              # atomic rename inside one export; overwrites like legacy
        elif not target.is_file():
            self.store.set_failed(upload_id, "staging file is missing")
            raise TusError(410, "upload failed: staging file is missing")
        resolved = target.resolve()
        meta = current["meta"]
        self.catalog.store.set_capture_meta(str(resolved), meta.get("title", ""), meta.get("reference", ""),
                                            meta.get("description", ""), source=UPLOADED_SOURCE)
        analysis_id, error = None, None
        if meta.get("analyze", True):
            try:
                analysis_id = self.catalog.analyze_async(resolved)
            except (OSError, ValueError) as exc:
                error = f"analysis: {exc}"
                log("tus.analyze_failed", level="warning", id=upload_id, error=str(exc)[:200])
        result = {"path": str(resolved), "analysis_id": analysis_id}
        self.store.set_complete(upload_id, result, error)
        log("tus.complete", id=upload_id, path=str(resolved), bytes=current["length"], analysis_id=analysis_id)
        return result
