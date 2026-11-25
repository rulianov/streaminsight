"""Resumable browser uploads in the monolith: tus 1.0.0 core + creation + expiration + termination at /v1/uploads
(cycle 20 W3, design docs/cycle20-pq-library-ingest-reports.md section 5; same semantics as media-catalog's tus.py).

State: SQLite table `uploads` in the app database (one process, so no lease). Data: `<staging>/<uuid>.part`; the
authoritative offset is always `fstat` of the part file. Finishing is a rename (same filesystem) or a copy + rename.

The module-level helpers (`safe_name`, `check_space`, `new_part`, `finalize_file`, `sha256_file`, `Checksums`) are
the staging/finalize toolkit that ingest (W5) and the inbox watcher (W9) reuse: names are never overwritten unless the
caller asks for it (only the legacy `uploads` target does), and free space is checked against MIN_FREE_BYTES.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import queue
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from email.utils import formatdate
from pathlib import Path
from typing import Any, Callable

from .library import INBOX_FOLDERS, NON_MEDIA_EXTENSIONS, LibraryRoots
from .monitor import MIN_FREE_BYTES, MonitorManager, clean_media_meta
from .pq_jobs import VIDEO_EXTENSIONS
from .store import Store
from .tsdetect import MIN_PACKETS, NOT_TS_MESSAGE, SNIFF_BYTES, TS_EXTENSIONS, sniff_bytes

TUS_VERSION = "1.0.0"
TUS_EXTENSIONS = "creation,expiration,termination"
OFFSET_CT = "application/offset+octet-stream"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CHUNK = 1 << 20
SPACE_CHECK_EVERY = 1 << 30
SYNC_EVERY = 128 << 20
DEFAULT_MAX_UPLOAD_BYTES = 50 << 30
DEFAULT_MAX_PQ_UPLOAD_BYTES = 2 << 40
DEFAULT_EXPIRY_S = 86400.0
JANITOR_S = 600.0
KEEP_FINISHED_S = 7 * 86400.0
ACTIVE_S = 600.0
READ_TIMEOUT_S = 60.0
UPLOADED_SOURCE = "Uploaded file"


# ---------------------------------------------------------------------------------------------- shared helpers
class NameClash(FileExistsError):
    """A file of that name already exists where the upload would land (answer 20.5: never overwrite)."""


class NoSpace(OSError):
    """Free space (or a quota) would drop below the reserve."""


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def safe_name(value: Any, extensions: tuple[str, ...]) -> str:
    """A plain file name (no directories, not hidden, printable, <= 255 bytes) with one of the allowed extensions."""
    if not isinstance(value, str):
        raise ValueError("unsupported file name")
    name = Path(value.replace("\\", "/")).name.strip()
    if (not name or name.startswith(".") or name.endswith((".part", ".tmp")) or len(name.encode()) > 255
            or not all(c.isprintable() for c in name)):
        raise ValueError("unsupported file name")
    if not name.lower().endswith(extensions):
        raise ValueError(f"unsupported file type: use {', '.join(extensions)}")
    return name


def check_space(directory: Path, needed: int, label: str, reserve: int = MIN_FREE_BYTES) -> None:
    """Refuse when writing `needed` more bytes would leave less than `reserve` free on the filesystem of directory."""
    free = shutil.disk_usage(directory).free
    if free - max(needed, 0) < reserve:
        raise NoSpace(f"not enough free space on {label} ({fmt_bytes(free)} free, "
                      f"{fmt_bytes(max(needed, 0) + reserve)} needed)")


def new_part(staging: Path) -> tuple[str, Path]:
    """An empty, exclusively created part file in the staging directory."""
    staging.mkdir(parents=True, exist_ok=True)
    part_id = str(uuid.uuid4())
    path = staging / f"{part_id}.part"
    with open(path, "xb"):
        pass
    return part_id, path


def _sync_file(path: Path) -> None:
    with open(path, "rb") as handle:
        os.fsync(handle.fileno())


def finalize_file(part: Path, directory: Path, name: str, overwrite: bool = False, label: str = "") -> Path:
    """Move a finished part file to directory/name. Without `overwrite` an existing name raises NameClash and nothing
    is replaced (hard link + unlink is atomic). Across filesystems the data is copied next to the target first.
    Idempotent: if the target already is the part (crash after the link), it just removes the part."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    label = label or str(directory)
    try:
        if target.exists() and os.path.samefile(part, target):
            part.unlink(missing_ok=True)
            return target.resolve()
    except FileNotFoundError:
        pass
    source = part
    if part.stat().st_dev != directory.stat().st_dev:
        source = directory / f".{name}.{uuid.uuid4().hex[:8]}.part"
        shutil.copyfile(part, source)
        _sync_file(source)
    try:
        if overwrite:
            os.replace(source, target)
        else:
            try:
                os.link(source, target)
            except FileExistsError:
                raise NameClash(f"a file named {name} already exists in {label}") from None
            except OSError:          # no hard links on this filesystem: check, then rename (not atomic)
                if target.exists():
                    raise NameClash(f"a file named {name} already exists in {label}") from None
                os.rename(source, target)
            else:
                source.unlink()
    except BaseException:
        if source != part:
            source.unlink(missing_ok=True)
        raise
    if source != part:
        part.unlink(missing_ok=True)
    return target.resolve()


def sha256_file(path: Path, stop: threading.Event | None = None) -> str | None:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(4 << 20):
            if stop is not None and stop.is_set():
                return None
            digest.update(chunk)
    return digest.hexdigest()


class Checksums:
    """Background SHA-256 of finished files, stored in capture_meta (valid while size and mtime match)."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.queue: queue.Queue[Path] = queue.Queue()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="checksums", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.queue.put(Path())

    def submit(self, path: Path) -> None:
        self.queue.put(Path(path))

    def record(self, path: Path, digest: str) -> None:
        stat = path.stat()
        self.store.update_media_meta(str(path), {"sha256": digest, "sha256_size": stat.st_size,
                                                 "sha256_mtime": stat.st_mtime})

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            path = self.queue.get()
            if self.stop_event.is_set():
                return
            try:
                before = path.stat()
                digest = sha256_file(path, self.stop_event)
                after = path.stat()
                if digest and (before.st_size, before.st_mtime) == (after.st_size, after.st_mtime):
                    self.record(path, digest)
            except OSError:
                pass


# ------------------------------------------------------------------------------ content check (cycle 32 WP2)
# Content decides, not the extension (cycle 27 rule, design docs/cycle32-upload-ux.md section 5). `safe_name` stays the
# identity-pinned original; these helpers are new and used by `ContentCheckedUploads` here and by media-catalog's tus.py.
CONTENT_CHECK = "ts-head"                  # value of the additive `X-SI-Content-Check` response header on OPTIONS
HEAD_BYTES = SNIFF_BYTES                   # the first 2 KB are enough to decide
PQ_NOT_VIDEO_MESSAGE = ("Picture quality needs a video file (MXF, MOV, MP4, MKV, AVI, Y4M, WebM, IVF, OBU, raw "
                        "H.264/HEVC/VVC) or an MPEG transport stream")


def non_media_message(value: Any) -> str | None:
    """The 400 text for a name with a known non-media extension (txt, json, csv, ...), else None. Other name rules
    (plain printable name, not hidden) stay with `safe_name`."""
    if not isinstance(value, str):
        return None
    name = Path(value.replace("\\", "/")).name.strip()
    if name and Path(name).suffix.lower() in NON_MEDIA_EXTENSIONS:
        return f"\u201c{name}\u201d is not a video file"
    return None


def check_upload_head(target: Any, name: str, head: bytes) -> str | None:
    """None when the upload may continue, else the 415 text. `target` is a Target or its id; `head` is the first
    min(HEAD_BYTES, length) bytes of the file. PQ targets: a VIDEO_EXTENSIONS name is unchanged (no check), any
    other name must be an MPEG transport stream. `uploads`: always an MPEG transport stream. A head too short to
    hold MIN_PACKETS packets (a tiny file) falls back to the extension, as `tsdetect.is_mpegts` does."""
    target_id = getattr(target, "id", target)
    suffix = Path(name).suffix.lower()
    pq = target_id != "uploads"
    if pq and suffix in VIDEO_EXTENSIONS:
        return None
    if len(head) >= (MIN_PACKETS - 1) * 188 + 1:
        is_ts = sniff_bytes(head)
    else:
        is_ts = suffix in TS_EXTENSIONS
    if is_ts:
        return None
    return PQ_NOT_VIDEO_MESSAGE if pq else NOT_TS_MESSAGE


# ---------------------------------------------------------------------------------------------- tus protocol
class TusError(Exception):
    def __init__(self, status: int, message: str, headers: dict[str, str] | None = None, close: bool = False) -> None:
        super().__init__(message)
        self.status, self.message, self.headers, self.close = status, message, headers or {}, close


@dataclass
class Reply:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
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


@dataclass
class Target:
    id: str
    label: str
    directory: Path
    extensions: tuple[str, ...]
    overwrite: bool
    max_bytes: int
    analyze: bool = False


class TusUploads:
    SCHEMA = """
        CREATE TABLE IF NOT EXISTS uploads (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, length INTEGER NOT NULL, target TEXT NOT NULL,
            meta TEXT NOT NULL, status TEXT NOT NULL, path TEXT, result TEXT, error TEXT,
            created REAL NOT NULL, updated REAL NOT NULL, expires REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS uploads_status_expires ON uploads(status, expires);
    """

    def __init__(self, manager: MonitorManager, roots: LibraryRoots,
                 analyze: Callable[[Path], int | None] | None = None) -> None:
        settings = manager.settings
        self.store = manager.store
        self.roots = roots
        self.analyze = analyze
        self.expiry_s = float(settings.get("upload_expiry_s", DEFAULT_EXPIRY_S))
        self.quotas: dict[str, int] = {k: int(v) for k, v in (settings.get("upload_quota_bytes") or {}).items()}
        self.staging = Path(settings.get("staging_dir") or manager.capture_dir.parent / ".staging")
        ts_max = int(settings.get("max_upload_bytes", DEFAULT_MAX_UPLOAD_BYTES))
        pq_max = int(settings.get("max_pq_upload_bytes", DEFAULT_MAX_PQ_UPLOAD_BYTES))
        self.targets = {
            "uploads": Target("uploads", "Uploads", roots.get("uploads").path, MonitorManager.MEDIA_EXTENSIONS,
                              True, ts_max, analyze=True),
            "pq-references": Target("pq-references", "PQ references", roots.get("pq-references").path,
                                    VIDEO_EXTENSIONS, False, pq_max),
            "pq-outputs": Target("pq-outputs", "PQ outputs", roots.get("pq-outputs").path, VIDEO_EXTENSIONS,
                                 False, pq_max),
            "pq-inbox": Target("pq-inbox", "PQ inbox", roots.get("pq-inbox").path, VIDEO_EXTENSIONS, False, pq_max),
        }
        self.max_size = max(target.max_bytes for target in self.targets.values())
        self.checksums = Checksums(self.store)
        self.locks: dict[str, threading.Lock] = {}
        self.locks_guard = threading.Lock()
        self.hashers: dict[str, tuple[int, Any]] = {}   # upload id -> (bytes hashed, sha256 object): no re-read
        self.usage: dict[str, tuple[float, int]] = {}
        self.stopping = threading.Event()
        with self.store.lock:
            self.store.db.executescript(self.SCHEMA)
            self.store.db.commit()
        try:
            self.staging.mkdir(parents=True, exist_ok=True)
        except OSError as exc:   # e.g. the capture folder's parent is read-only for the service: use the data folder
            fallback = Path(settings["database"]).parent / ".staging"
            print(f"warning: upload staging {self.staging} is not usable ({exc}); using {fallback}")
            self.staging = fallback
            self.staging.mkdir(parents=True, exist_ok=True)
        self.same_fs = {tid: self._same_fs(t.directory) for tid, t in self.targets.items()}
        if not all(self.same_fs.values()):
            print(f"warning: upload staging {self.staging} is on another filesystem than some targets; "
                  "finishing an upload will copy the file")

    def _same_fs(self, directory: Path) -> bool:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            return directory.stat().st_dev == self.staging.stat().st_dev
        except OSError:
            return False

    def start(self) -> None:
        self.checksums.start()
        threading.Thread(target=self._janitor_loop, name="tus-janitor", daemon=True).start()

    def stop(self) -> None:
        self.stopping.set()
        self.checksums.stop()

    # ------------------------------------------------------------------ rows
    def _row(self, upload_id: str) -> dict[str, Any] | None:
        with self.store.lock:
            row = self.store.db.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["meta"] = json.loads(item["meta"])
        item["result"] = json.loads(item["result"]) if item["result"] else None
        return item

    def _update(self, upload_id: str, **values: Any) -> None:
        values["updated"] = time.time()
        for key in ("result",):
            if key in values and values[key] is not None:
                values[key] = json.dumps(values[key])
        with self.store.lock:
            self.store.db.execute(f"UPDATE uploads SET {', '.join(f'{k}=?' for k in values)} WHERE id=?",
                                  (*values.values(), upload_id))
            self.store.db.commit()

    def part_path(self, upload_id: str) -> Path:
        return self.staging / f"{upload_id}.part"

    def _lock(self, upload_id: str) -> threading.Lock:
        with self.locks_guard:
            return self.locks.setdefault(upload_id, threading.Lock())

    def _forget(self, upload_id: str) -> None:
        self.hashers.pop(upload_id, None)
        with self.locks_guard:
            self.locks.pop(upload_id, None)

    def load(self, upload_id: str) -> dict[str, Any]:
        """The row, or 404 (unknown / not a UUID) or 410 (expired, terminated, failed)."""
        if not UUID_RE.fullmatch(upload_id or ""):
            raise TusError(404, "upload not found")
        row = self._row(upload_id)
        if row is None:
            raise TusError(404, "upload not found")
        if row["status"] == "receiving" and row["expires"] < time.time():
            self._end(upload_id, "terminated", "expired")
            raise TusError(410, "upload expired")
        if row["status"] in ("terminated", "failed"):
            raise TusError(410, "upload " + row["status"] + (": " + row["error"] if row.get("error") else ""))
        return row

    def _end(self, upload_id: str, status: str, error: str) -> None:
        self._update(upload_id, status=status, error=error)
        self.part_path(upload_id).unlink(missing_ok=True)
        self._forget(upload_id)

    def offset_of(self, row: dict[str, Any]) -> int:
        if row["status"] in ("stored", "complete"):
            return row["length"]
        try:
            with open(self.part_path(row["id"]), "rb") as handle:
                return os.fstat(handle.fileno()).st_size
        except FileNotFoundError:
            self._update(row["id"], status="failed", error="staging file is missing")
            raise TusError(410, "upload failed: staging file is missing")

    # ------------------------------------------------------------------ quota and space
    def _target_dir(self, target: Target, meta: dict[str, Any]) -> Path:
        if target.id == "pq-inbox":
            folder = {role: name for name, role in INBOX_FOLDERS.items()}.get(meta.get("role") or "", "other")
            return target.directory / folder
        return target.directory

    def _used(self, target: Target) -> int:
        cached = self.usage.get(target.id)
        if cached and time.time() - cached[0] < 30:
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

    def _pending(self, target_id: str, exclude: str = "") -> int:
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT id, length FROM uploads WHERE status='receiving' AND target=? AND id<>? AND expires>?",
                (target_id, exclude, time.time())).fetchall()
        pending = 0
        for row in rows:
            try:
                pending += max(0, row["length"] - self.part_path(row["id"]).stat().st_size)
            except OSError:
                continue
        return pending

    def _check_room(self, target: Target, upload_id: str, remaining: int) -> None:
        pending = self._pending(target.id, upload_id) + remaining
        try:
            check_space(self.staging, pending, target.label)
            if not self.same_fs[target.id]:
                check_space(target.directory, pending, target.label)
        except NoSpace as exc:
            raise TusError(507, str(exc), close=True)
        quota = self.quotas.get(target.id)
        if quota:
            used = self._used(target)
            if used + pending > quota:
                raise TusError(507, f"upload quota of {target.label} exceeded ({fmt_bytes(used)} used, "
                                    f"{fmt_bytes(pending)} pending, quota {fmt_bytes(quota)})", close=True)

    # ------------------------------------------------------------------ OPTIONS / POST
    def options(self) -> Reply:
        return Reply(204, {"Tus-Version": TUS_VERSION, "Tus-Extension": TUS_EXTENSIONS,
                           "Tus-Max-Size": str(self.max_size),
                           "X-SI-Targets": ",".join(f"{t.id}={t.max_bytes}" for t in self.targets.values())})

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
        try:
            name = safe_name(meta.get("filename", ""), target.extensions)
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
        directory = self._target_dir(target, clean)
        if not target.overwrite:
            if (directory / name).exists():
                raise TusError(409, f"a file named {name} already exists in {target.label}")
            with self.store.lock:
                rows = self.store.db.execute(
                    "SELECT meta FROM uploads WHERE status='receiving' AND target=? AND filename=? AND updated>?",
                    (target.id, name, time.time() - ACTIVE_S)).fetchall()
            if any(self._target_dir(target, json.loads(r["meta"])) == directory for r in rows):
                raise TusError(409, f"another upload of {name} to {target.label} is in progress")
        self._check_room(target, "", length)
        upload_id, part = new_part(self.staging)
        now = time.time()
        try:
            with self.store.lock:
                self.store.db.execute(
                    "INSERT INTO uploads(id,filename,length,target,meta,status,created,updated,expires) "
                    "VALUES(?,?,?,?,?,'receiving',?,?,?)",
                    (upload_id, name, length, target.id, json.dumps(clean), now, now, now + self.expiry_s))
                self.store.db.commit()
        except Exception:
            part.unlink(missing_ok=True)
            raise
        return Reply(201, {"Location": f"/v1/uploads/{upload_id}", "Upload-Expires": http_date(now + self.expiry_s)},
                     {"id": upload_id, "filename": name, "length": length, "target": target.id})

    # ------------------------------------------------------------------ HEAD / GET / DELETE
    def head(self, upload_id: str) -> Reply:
        row = self.load(upload_id)
        offset = self.offset_of(row)
        if row["status"] in ("receiving", "stored") and offset == row["length"]:
            lock = self._lock(upload_id)
            if lock.acquire(blocking=False):      # all bytes are there but nobody finished (restart): finish now
                try:
                    self._finalise(self.load(upload_id))
                except TusError:
                    pass
                finally:
                    lock.release()
            row = self.load(upload_id)
            offset = self.offset_of(row)
        return Reply(200, {"Upload-Offset": str(offset), "Upload-Length": str(row["length"]),
                           "Upload-Expires": http_date(row["expires"]), "Cache-Control": "no-store"})

    def info(self, upload_id: str) -> dict[str, Any]:
        row = self.load(upload_id)
        result = row.get("result") or {}
        return {"id": row["id"], "filename": row["filename"], "length": row["length"], "target": row["target"],
                "offset": self.offset_of(row), "status": row["status"],
                "path": row.get("path") if row["status"] in ("stored", "complete") else None,
                "analysis_id": result.get("analysis_id"), "sha256": result.get("sha256"), "error": row.get("error"),
                "expires": http_date(row["expires"])}

    def terminate(self, upload_id: str) -> Reply:
        row = self.load(upload_id)
        if row["status"] == "receiving":
            with self._lock(upload_id):
                self._end(upload_id, "terminated", "terminated by client")
        return Reply(204)

    # ------------------------------------------------------------------ PATCH
    def patch(self, rfile: Any, headers: Any, upload_id: str, set_timeout: Callable[[float], None] | None = None
              ) -> Reply:
        row = self.load(upload_id)
        if not (headers.get("Content-Type") or "").lower().startswith(OFFSET_CT):
            raise TusError(415, f"Content-Type must be {OFFSET_CT}", close=True)
        try:
            request_offset = int(headers.get("Upload-Offset", ""))
            content_length = int(headers.get("Content-Length", ""))
        except ValueError:
            raise TusError(400, "invalid Upload-Offset or Content-Length", close=True)
        if request_offset < 0 or content_length < 0:
            raise TusError(400, "invalid Upload-Offset or Content-Length", close=True)
        if row["status"] != "receiving":
            if request_offset == row["length"] and content_length == 0:
                return Reply(204, {"Upload-Offset": str(row["length"])})
            raise TusError(409, "upload is complete", {"Upload-Offset": str(row["length"])}, close=True)
        if request_offset + content_length > row["length"]:
            raise TusError(413, "body exceeds the declared Upload-Length", close=True)
        lock = self._lock(upload_id)
        if not lock.acquire(blocking=False):
            raise TusError(423, "upload is being written by another request", {"Retry-After": "5"}, close=True)
        try:
            return self._write(rfile, row, request_offset, content_length, set_timeout)
        finally:
            lock.release()

    def _write(self, rfile: Any, row: dict[str, Any], request_offset: int, content_length: int,
               set_timeout: Callable[[float], None] | None) -> Reply:
        upload_id, length = row["id"], row["length"]
        target = self.targets[row["target"]]
        try:
            handle = open(self.part_path(upload_id), "r+b")
        except FileNotFoundError:
            self._update(upload_id, status="failed", error="staging file is missing")
            raise TusError(410, "upload failed: staging file is missing", close=True)
        error: TusError | None = None
        with handle:
            size = os.fstat(handle.fileno()).st_size
            if request_offset != size:
                raise TusError(409, "Upload-Offset does not match the stored offset", {"Upload-Offset": str(size)},
                               close=True)
            hashed = self.hashers.get(upload_id)
            if request_offset == 0:
                hashed = (0, hashlib.sha256())
            if hashed is None or hashed[0] != request_offset:
                hashed = None
            digest = hashed[1] if hashed else None
            handle.seek(request_offset)
            if set_timeout:
                set_timeout(READ_TIMEOUT_S)
            remaining, unsynced, since_check = content_length, 0, 0
            written = request_offset
            try:
                while remaining and not self.stopping.is_set():
                    try:
                        chunk = rfile.read(min(remaining, CHUNK))
                    except OSError:                     # client gone or stalled: keep what we have
                        break
                    if not chunk:
                        break
                    handle.write(chunk)
                    if digest is not None:
                        digest.update(chunk)
                    remaining -= len(chunk)
                    written += len(chunk)
                    unsynced += len(chunk)
                    since_check += len(chunk)
                    if unsynced >= SYNC_EVERY:
                        handle.flush()
                        os.fsync(handle.fileno())
                        unsynced = 0
                    if since_check >= SPACE_CHECK_EVERY and remaining:
                        since_check = 0
                        try:
                            self._check_room(target, upload_id, length - written)
                        except TusError as exc:
                            error = exc
                            break
                handle.flush()
                os.fsync(handle.fileno())
                if hasattr(os, "posix_fadvise"):
                    os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                stored = os.fstat(handle.fileno()).st_size
            except OSError as exc:
                self.hashers.pop(upload_id, None)
                raise TusError(500, f"upload write failed: {exc}", close=True)
        message = self._head_check(row, request_offset, stored)
        if message:
            self.hashers.pop(upload_id, None)
            self._end(upload_id, "failed", message)
            raise TusError(415, message, close=True)
        if digest is not None and stored == written:
            self.hashers[upload_id] = (stored, digest)
        else:
            self.hashers.pop(upload_id, None)
        expires = time.time() + self.expiry_s
        self._update(upload_id, expires=expires)
        if error is not None:
            error.headers["Upload-Offset"] = str(stored)
            raise error
        headers = {"Upload-Offset": str(stored), "Upload-Expires": http_date(expires)}
        if stored == length:
            result = self._finalise(self._row(upload_id) or row)
            headers["X-SI-Path"] = result["path"]
            if result.get("analysis_id") is not None:
                headers["X-SI-Analysis-Id"] = str(result["analysis_id"])
        return Reply(204, headers, close=remaining > 0)

    def _head_check(self, row: dict[str, Any], request_offset: int, stored: int) -> str | None:
        """Content check hook, called after every PATCH write. The base class checks nothing (names only)."""
        return None

    # ------------------------------------------------------------------ finishing
    def _finalise(self, row: dict[str, Any]) -> dict[str, Any]:
        """receiving -> stored (target path recorded) -> moved -> metadata -> analysis -> complete. Idempotent; the
        caller holds the upload's lock."""
        upload_id = row["id"]
        if row["status"] == "complete":
            return row["result"] or {}
        target = self.targets[row["target"]]
        meta = row["meta"]
        directory = self._target_dir(target, meta)
        destination = Path(row["path"]) if row.get("path") else directory / row["filename"]
        part = self.part_path(upload_id)
        if row["status"] == "receiving":
            self._update(upload_id, status="stored", path=str(destination))
        if part.exists():
            try:
                final = finalize_file(part, destination.parent, destination.name, target.overwrite, target.label)
            except NameClash as exc:
                self._end(upload_id, "failed", str(exc))
                raise TusError(409, str(exc), close=True)
            except OSError as exc:
                self._update(upload_id, status="failed", error=f"cannot move the file: {exc}")
                raise TusError(500, f"cannot move the file: {exc}", close=True)
        elif destination.is_file():
            final = destination.resolve()
        else:
            self._end(upload_id, "failed", "staging file is missing")
            raise TusError(410, "upload failed: staging file is missing", close=True)
        fields = {key: meta[key] for key in ("title", "reference", "description", "role", "tags", "settings")
                  if key in meta}
        fields["source"] = UPLOADED_SOURCE
        fields["origin"] = {"kind": "upload", "target": target.id, "upload_id": upload_id,
                            "filename": row["filename"], "imported_at": time.time()}
        self.store.update_media_meta(str(final), fields)
        digest_value = None
        hashed = self.hashers.pop(upload_id, None)
        if hashed and hashed[0] == row["length"]:
            digest_value = hashed[1].hexdigest()
            self.checksums.record(final, digest_value)
        else:
            self.checksums.submit(final)
        analysis_id, error = None, None
        if meta.get("analyze") and self.analyze is not None:
            try:
                analysis_id = self.analyze(final)
            except (OSError, ValueError) as exc:
                error = f"analysis: {exc}"
        result = {"path": str(final), "analysis_id": analysis_id, "sha256": digest_value}
        self._update(upload_id, status="complete", result=result, error=error, path=str(final))
        self._forget(upload_id)
        self.usage.pop(target.id, None)
        return result

    # ------------------------------------------------------------------ janitor
    def janitor(self, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        with self.store.lock:
            expired = [r["id"] for r in self.store.db.execute(
                "SELECT id FROM uploads WHERE status='receiving' AND expires<?", (now,))]
            self.store.db.execute("DELETE FROM uploads WHERE status IN ('complete','failed','terminated') "
                                  "AND updated<?", (now - KEEP_FINISHED_S,))
            self.store.db.commit()
            live = {r["id"] for r in self.store.db.execute(
                "SELECT id FROM uploads WHERE status IN ('receiving','stored')")}
        for upload_id in expired:
            self._end(upload_id, "terminated", "expired")
        orphans = 0
        for part in self.staging.glob("*.part"):
            try:
                if part.stem not in live and part.stat().st_mtime < now - self.expiry_s:
                    part.unlink()
                    orphans += 1
            except OSError:
                continue
        return {"expired": len(expired), "orphans": orphans}

    def _janitor_loop(self) -> None:
        while not self.stopping.wait(JANITOR_S):
            try:
                self.janitor()
            except Exception as exc:  # never let the janitor die
                print(f"tus janitor: {exc}")


class ContentCheckedUploads(TusUploads):
    """TusUploads where content decides (cycle 32 WP2): any plain file name is accepted at creation (known non-media
    extensions refused with a readable 400), and when the first 2 KB (or the whole file when smaller) have arrived a
    file that is not what the target needs ends the upload with 415, the part file is deleted and the row fails.
    OPTIONS carries `X-SI-Content-Check: ts-head` so a client knows. The identity-pinned TusUploads.__init__/create
    stay untouched: the targets' extension filter is opened here ("" matches every name) and the non-media rule
    runs first in `create`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for target in self.targets.values():
            target.extensions = ("",)

    def options(self) -> Reply:
        reply = super().options()
        reply.headers["X-SI-Content-Check"] = CONTENT_CHECK
        return reply

    def create(self, headers: Any) -> Reply:
        try:
            meta = parse_metadata(headers.get("Upload-Metadata"))
        except ValueError:
            meta = {}                       # the original reports the same error
        message = non_media_message(meta.get("filename"))
        if message:
            raise TusError(400, message)
        return super().create(headers)

    def _head_check(self, row: dict[str, Any], request_offset: int, stored: int) -> str | None:
        need = min(HEAD_BYTES, row["length"])
        if request_offset >= need or stored < need:
            return None                     # decided earlier, or the first 2 KB are not there yet
        try:
            with open(self.part_path(row["id"]), "rb") as handle:
                head = handle.read(need)
        except OSError:
            return None
        return check_upload_head(row["target"], row["filename"], head)
