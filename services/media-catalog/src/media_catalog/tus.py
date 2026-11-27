"""Resumable uploads: tus 1.0.0 (core + creation + expiration + termination), design docs/design/cycle5-media-catalog.md 2.6.

State: PostgreSQL `uploads` (session, lease, status). Data: `<staging>/<uuid>.part` on the same NFS export as `uploads/`, so
finishing is one atomic rename. The authoritative offset is `os.fstat` of a freshly opened part file, never the database:
a hard-killed pod leaves the bytes the kernel flushed, and the next HEAD reports exactly those.

1.2.0 (cycle 20 W1c, design docs/design/cycle20-pq-library-ingest-reports.md section 5): the monolith's targets and rules
(`streamscope.uploads.TusUploads.create`): `Upload-Metadata` keys `target` (uploads | pq-references | pq-outputs | pq-inbox),
`role`, `tags` and `settings` (JSON), PQ video extensions and refuse-on-collision for the PQ targets, `Tus-Max-Size` per target,
free-space reserve and optional quotas checked at creation and every GiB written. Finishing goes through the monolith's
`finalize_file` (never overwrites outside `uploads`), the metadata through `update_media_meta` with `origin`, and a background
SHA-256 (`streamscope.uploads.Checksums`).
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from email.utils import formatdate
from pathlib import Path
from typing import Any

from streamscope.library import INBOX_FOLDERS
from streamscope.monitor import MonitorManager, clean_media_meta
from streamscope.pq_jobs import VIDEO_EXTENSIONS
from streamscope.uploads import (CONTENT_CHECK, HEAD_BYTES, Checksums, NameClash, NoSpace, Target, check_space,
                                 check_upload_head, finalize_file, fmt_bytes, non_media_message, safe_name)

from .adapters import UPLOADED_SOURCE, Catalog
from .config import Config
from .log import log
from .writeback import SYNC_EVERY, Flusher, flush_and_drop

TUS_VERSION = "1.0.0"
TUS_EXTENSIONS = "creation,expiration,termination"
OFFSET_CT = "application/offset+octet-stream"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CHUNK = 1 << 20
LEASE_RENEW_S = 5.0
SPACE_CHECK_EVERY = 1 << 30      # streamscope.uploads.SPACE_CHECK_EVERY
ACTIVE_S = 600.0                 # a receiving upload of the same name younger than this blocks a second one (monolith ACTIVE_S)
USAGE_CACHE_S = 30.0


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
    def __init__(self, cfg: Config, store: Any, catalog: Catalog, abort: threading.Event | None = None,
                 checksums: Any = None) -> None:
        self.cfg, self.store, self.catalog = cfg, store, catalog
        self.abort = abort or threading.Event()          # set when the SIGTERM drain time is over
        self.throttle = Throttle(cfg.upload_write_mbps)
        pq = Path(cfg.pq_dir or f"{cfg.mount}/pq")
        ts_max, pq_max = cfg.max_upload_bytes, cfg.max_pq_upload_bytes
        # The monolith's TusUploads.targets (same ids, labels, extensions, overwrite rule and analysis flag).
        self.targets = {
            "uploads": Target("uploads", "Uploads", Path(cfg.upload_dir), MonitorManager.MEDIA_EXTENSIONS, True, ts_max,
                              analyze=True),
            "pq-references": Target("pq-references", "PQ references", pq / "references", VIDEO_EXTENSIONS, False, pq_max),
            "pq-outputs": Target("pq-outputs", "PQ outputs", pq / "outputs", VIDEO_EXTENSIONS, False, pq_max),
            "pq-inbox": Target("pq-inbox", "PQ inbox", pq / "inbox", VIDEO_EXTENSIONS, False, pq_max),
        }
        self.max_size = max(target.max_bytes for target in self.targets.values())
        self.quotas = dict(cfg.upload_quotas or {})
        self.usage: dict[str, tuple[float, int]] = {}
        self.checksums = checksums if checksums is not None else (Checksums(catalog.store) if cfg.checksums else None)

    def start(self) -> None:
        """Start the background checksum thread (serve() calls this; tests run without it)."""
        if self.checksums is not None and getattr(self.checksums, "thread", True) is None:
            self.checksums.start()

    # ------------------------------------------------------------------ targets, quota and space (monolith rules)
    @staticmethod
    def target_dir(target: Target, meta: dict[str, Any]) -> Path:
        if target.id == "pq-inbox":
            folder = {role: name for name, role in INBOX_FOLDERS.items()}.get(meta.get("role") or "", "other")
            return target.directory / folder
        return target.directory

    def _same_fs(self, directory: Path) -> bool:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            return directory.stat().st_dev == self.cfg.staging_path.stat().st_dev
        except OSError:
            return False

    def _used(self, target: Target) -> int:
        cached = self.usage.get(target.id)
        if cached and time.time() - cached[0] < USAGE_CACHE_S:
            return cached[1]
        total = 0
        for path in target.directory.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
        self.usage[target.id] = (time.time(), total)
        return total

    def _pending(self, target_id: str, exclude: str | None = None) -> int:
        pending = 0
        for row in self.store.receiving(target_id, exclude=exclude):
            try:
                pending += max(0, row["length"] - self.part_path(row["id"]).stat().st_size)
            except OSError:
                continue
        return pending

    def check_room(self, target: Target, upload_id: str | None, remaining: int) -> None:
        """TusUploads._check_room: free-space reserve on staging (and the target when on another filesystem), quota."""
        pending = self._pending(target.id, upload_id) + remaining
        try:
            check_space(self.cfg.staging_path, pending, target.label)
            if not self._same_fs(target.directory):
                check_space(target.directory, pending, target.label)
        except NoSpace as exc:
            raise TusError(507, str(exc), close=True)
        quota = self.quotas.get(target.id)
        if quota:
            used = self._used(target)
            if used + pending > quota:
                raise TusError(507, f"upload quota of {target.label} exceeded ({fmt_bytes(used)} used, "
                                    f"{fmt_bytes(pending)} pending, quota {fmt_bytes(quota)})", close=True)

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
                           "Tus-Max-Size": str(self.max_size),
                           "X-SI-Targets": ",".join(f"{t.id}={t.max_bytes}" for t in self.targets.values()),
                           "X-SI-Content-Check": CONTENT_CHECK})      # cycle 32 WP2: the server checks content

    def create(self, headers: Any) -> Reply:
        if headers.get("Upload-Defer-Length") is not None:
            raise TusError(400, "Upload-Defer-Length is not supported")
        try:
            meta = parse_metadata(headers.get("Upload-Metadata"))
        except ValueError as exc:
            raise TusError(400, str(exc))
        target = self.targets.get(meta.get("target") or "uploads")
        if target is None:
            raise TusError(400, f"target must be one of: {', '.join(self.targets)}")
        # 1.5.0 (cycle 32): content decides, not the extension. Known non-media extensions are refused here with a readable
        # text; any other plain name is accepted and the first 2 KB are checked by `check_upload_head` in PATCH.
        message = non_media_message(meta.get("filename"))
        if message:
            raise TusError(400, message)
        try:
            # 1.1.0 compatibility: a missing filename key means capture.ts for the legacy target (the monolith refuses it).
            name = safe_name(meta.get("filename", "capture.ts" if target.id == "uploads" else ""), ("",))
        except ValueError as exc:
            raise TusError(400, "unsupported capture file name" if target.id == "uploads" else str(exc))
        try:
            length = int(headers.get("Upload-Length", ""))
        except ValueError:
            raise TusError(400, "invalid upload size")
        if length <= 0:
            raise TusError(400, "invalid upload size")
        if length > target.max_bytes:
            raise TusError(413, f"the file is larger than the {fmt_bytes(target.max_bytes)} limit of {target.label}",
                           {"Tus-Max-Size": str(target.max_bytes)})
        fields: dict[str, Any] = {key: meta.get(key, "") for key in ("title", "reference", "description")}
        try:
            for key in ("tags", "settings"):
                if meta.get(key):
                    fields[key] = json.loads(meta[key])
        except ValueError:
            raise TusError(400, "tags and settings must be JSON")
        if meta.get("role"):
            fields["role"] = meta["role"]
        try:
            clean = clean_media_meta(fields)
        except ValueError as exc:
            raise TusError(400, str(exc))
        clean["analyze"] = target.analyze and meta.get("analyze", "true").strip().lower() not in ("false", "0", "no")
        directory = self.target_dir(target, clean)
        if not target.overwrite:
            if (directory / name).exists():
                raise TusError(409, f"a file named {name} already exists in {target.label}")
            if any(self.target_dir(target, r["meta"] or {}) == directory
                   for r in self.store.receiving(target.id, filename=name, active_s=ACTIVE_S)):
                raise TusError(409, f"another upload of {name} to {target.label} is in progress")
        self.check_room(target, None, length)
        upload_id = str(uuid.uuid4())
        self.cfg.staging_path.mkdir(parents=True, exist_ok=True)
        with open(self.part_path(upload_id), "xb"):
            pass
        try:
            row = self.store.create_upload(upload_id, name, length, clean, self.cfg.upload_expiry_s, target.id)
        except Exception:
            self._unlink_part(upload_id)
            raise
        return Reply(201, {"Location": f"/v1/uploads/{upload_id}", "Upload-Expires": self._expires_header(row)},
                     {"id": upload_id, "filename": name, "length": length, "target": target.id})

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
        return {"id": row["id"], "filename": row["filename"], "length": row["length"],
                "target": row.get("target_id") or "uploads", "offset": self.offset_of(row), "status": row["status"],
                "path": (result.get("path") or row.get("target")) if row["status"] in ("stored", "complete") else None,
                "analysis_id": result.get("analysis_id"), "sha256": result.get("sha256"), "error": row.get("error"),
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
            target = self.targets.get(row.get("target_id") or "uploads", self.targets["uploads"])
            since_check, written, room_error = 0, request_offset, None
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
                    written += len(chunk)
                    since_check += len(chunk)
                    if since_check >= SPACE_CHECK_EVERY and remaining:
                        since_check = 0
                        try:
                            self.check_room(target, upload_id, length - written)
                        except TusError as exc:
                            room_error = exc
                            break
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
        message = self._head_check(row, request_offset, stored)
        if message:                                              # cycle 32: not what the target needs: end it now
            self.store.set_failed(upload_id, message)
            self._unlink_part(upload_id)
            raise TusError(415, message, close=True)
        if lost or not self.store.commit_offset(upload_id, token, stored, self.cfg.upload_expiry_s):
            raise TusError(423, "the upload lease was lost", {"Retry-After": "5", "Upload-Offset": str(stored)}, close=True)
        if room_error is not None:
            room_error.headers["Upload-Offset"] = str(stored)
            raise room_error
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

    def _head_check(self, row: dict[str, Any], request_offset: int, stored: int) -> str | None:
        """The 415 text when the first 2 KB (or the whole file when smaller) have arrived and are not what the target
        needs (`streamscope.uploads.check_upload_head`, shared with the monolith), else None."""
        need = min(HEAD_BYTES, row["length"])
        if request_offset >= need or stored < need:
            return None                                          # decided by an earlier PATCH, or not enough bytes yet
        try:
            with open(self.part_path(row["id"]), "rb") as handle:
                head = handle.read(need)
        except OSError:
            return None
        return check_upload_head(row.get("target_id") or "uploads", row["filename"], head)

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
        """Idempotent: stored -> move into the target (finalize_file) -> metadata -> checksum -> analysis -> complete.
        Returns {path, analysis_id, sha256}."""
        upload_id = row["id"]
        current = self.store.get_upload(upload_id)
        if current is None:
            raise TusError(404, "upload not found")
        if current["status"] == "complete":
            return current["result"] or {}
        if current["status"] not in ("receiving", "stored"):
            raise TusError(410, "upload " + current["status"])
        target = self.targets.get(current.get("target_id") or "uploads", self.targets["uploads"])
        meta = current["meta"] or {}
        part = self.part_path(upload_id)
        # The `target` column holds the destination once stored: a retry after a crash lands in the same place.
        if current["status"] == "stored" and current.get("target"):
            destination = Path(current["target"])
        else:
            destination = self.target_dir(target, meta) / current["filename"]
        if not self.store.set_stored(upload_id, str(destination), current["length"]):
            raise TusError(410, "upload ended")
        if part.exists():
            try:
                final = finalize_file(part, destination.parent, destination.name, target.overwrite, target.label)
            except NameClash as exc:
                self.store.set_failed(upload_id, str(exc))
                self._unlink_part(upload_id)
                raise TusError(409, str(exc), close=True)
            except OSError as exc:
                self.store.set_failed(upload_id, f"cannot move the file: {exc}")
                raise TusError(500, f"cannot move the file: {exc}", close=True)
        elif destination.is_file():
            final = destination.resolve()
        else:
            self.store.set_failed(upload_id, "staging file is missing")
            raise TusError(410, "upload failed: staging file is missing")
        fields = {key: meta[key] for key in ("title", "reference", "description", "role", "tags", "settings") if key in meta}
        fields["source"] = UPLOADED_SOURCE
        fields["origin"] = {"kind": "upload", "target": target.id, "upload_id": upload_id, "filename": current["filename"],
                            "imported_at": time.time()}
        self.catalog.store.update_media_meta(str(final), fields)
        if self.checksums is not None:
            self.checksums.submit(final)
        analysis_id, error = None, None
        if target.analyze and meta.get("analyze", True):
            try:
                analysis_id = self.catalog.analyze_async(final)
            except (OSError, ValueError) as exc:
                error = f"analysis: {exc}"
                log("tus.analyze_failed", level="warning", id=upload_id, error=str(exc)[:200])
        result = {"path": str(final), "analysis_id": analysis_id, "sha256": None}
        self.store.set_complete(upload_id, result, error)
        self.usage.pop(target.id, None)
        log("tus.complete", id=upload_id, path=str(final), target=target.id, bytes=current["length"], analysis_id=analysis_id)
        return result
