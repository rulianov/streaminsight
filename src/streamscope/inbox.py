"""PQ inbox watcher: finished-upload detection, sidecar metadata, pick-up into the library, quota close (cycle 20 W9).

Design: docs/cycle20-pq-library-ingest-reports.md 6A.3-6A.5. Polling (not inotify: inotify does not see writes made by
NFS clients). A file is complete when
* the FTP child reported it (`on_file_received`): immediately;
* it appeared by rename into its final name (a temp name of the same size vanished, or it was already old when first
  seen): after RENAME_CONFIRM_S of unchanged size;
* otherwise after `quiet_s` (default 60) of unchanged size and mtime.
Then: metadata from `<file>.si.json` (consumed) > subfolder role > account defaults > title = stem; auto-move
`references/` -> pq/references and `encodes/` -> pq/outputs (never overwriting: a clash leaves the file in `conflict`);
checksum queued; event UPLOAD_RECEIVED logged.

Files that comparisons reference (cycle 21 fix): users often start a PQ comparison on an inbox file before it is picked
up. Every move out of the inbox (auto or manual) goes through `PqJobs.relocate`: while a *running* comparison decodes
the file the move waits (state `in-use`, retried every scan); otherwise the file is moved and, under the queue lock,
every queued/finished/failed job and its result file get the new path (reports and the frame viewer read those). The
old -> new path map is kept (`moved_file`, last MOVED_KEEP entries), so a page or link still holding the inbox path
resolves to the moved file (`moved_path`, used by PQ submit and the media/frame API).

Quota: above `quota_bytes`, or with less than MIN_FREE_BYTES + 10 GiB free, every inbox folder the app owns is set to
0555 (stops writes from all four protocols) and the FTP child answers 552; it reopens (2775) below 90 %.
"""
from __future__ import annotations

import json
import os
import pwd
import shutil
import stat as statmod
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .library import INBOX_FOLDERS, LIBRARY_EXTENSIONS
from .monitor import MIN_FREE_BYTES, clean_media_meta
from .pq_jobs import FileInUse
from .uploads import NameClash, finalize_file, fmt_bytes

SCAN_S = 5.0
RENAME_CONFIRM_S = 10.0
SIDECAR = ".si.json"
SIDECAR_LIMIT = 64 << 10
SIDECAR_FIELDS = ("title", "description", "reference", "role", "tags", "settings")
MARGIN_BYTES = 10 << 30
OPEN_MODE = 0o2775
CLOSED_MODE = 0o555
TEMP_SUFFIXES = (".part", ".filepart", ".tmp", ".partial", ".crdownload")
MOVE_TARGETS = {"pq-references": "references", "pq-outputs": "outputs"}
AUTO_MOVE = {"references": "pq-references", "encodes": "pq-outputs"}
KEEP_MOVED_S = 3600.0
MOVED_KEEP = 5000


def is_temp(name: str) -> bool:
    """Names upload clients use while writing (and that the watcher never picks up)."""
    return (name.startswith(".") or name.startswith("~$") or name.lower().endswith(TEMP_SUFFIXES)
            or name.endswith(SIDECAR))


def temp_owner(name: str) -> str | None:
    """The final name a temp name will be renamed to, when it can be told (`x.mov.filepart`, `.x.mov.AbC123`)."""
    low = name.lower()
    for suffix in TEMP_SUFFIXES:
        if low.endswith(suffix):
            return name[: -len(suffix)]
    if name.startswith(".") and name.count(".") >= 2:      # rsync: .<name>.XXXXXX
        return name[1:].rsplit(".", 1)[0]
    return None


class InboxWatcher:
    def __init__(self, inbox: Path, roots: Any, store: Any, checksums: Any = None,
                 settings: Callable[[], dict[str, Any]] | None = None,
                 on_closed: Callable[[str | None], None] | None = None,
                 account_for: Callable[[str], dict[str, Any] | None] | None = None,
                 clock: Callable[[], float] = time.time,
                 disk_usage: Callable[[Path], Any] = shutil.disk_usage,
                 relocate: Callable[[Path, Callable[[], Path]], Path] | None = None,
                 moved_file: Path | None = None) -> None:
        self.inbox = Path(inbox).resolve()
        self.roots = roots
        self.store = store
        self.checksums = checksums
        self.settings = settings or (lambda: {"quota_bytes": 200 << 30, "quiet_s": 60, "auto_move": True})
        self.on_closed = on_closed
        self.account_for = account_for or (lambda name: None)
        self.clock = clock
        self.disk_usage = disk_usage
        self.relocate = relocate
        self.moved_file = Path(moved_file) if moved_file else None
        self.moved: dict[str, list[Any]] = {}            # old inbox path -> [new path, moved at]
        if self.moved_file is not None:
            try:
                data = json.loads(self.moved_file.read_text())
                self.moved = {str(k): [str(v[0]), float(v[1])] for k, v in data.items()}
            except (OSError, ValueError, TypeError, IndexError, AttributeError):
                self.moved = {}
        self.lock = threading.RLock()
        self.files: dict[str, dict[str, Any]] = {}       # absolute path -> tracking record
        self.temps: dict[str, tuple[int, str]] = {}      # temp path -> (size, final name it belongs to)
        self.ftp_done: dict[str, dict[str, str]] = {}    # absolute path -> {account, client}
        self.closed: str | None = None
        self.used = 0
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None

    # ------------------------------------------------------------------ thread
    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="inbox-watcher", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()

    def _loop(self) -> None:
        while not self.stopping.wait(SCAN_S):
            try:
                self.scan()
            except Exception as exc:   # never let the watcher die
                print(f"inbox watcher: {exc}")

    # ------------------------------------------------------------------ events
    def ftp_received(self, path: str, account: str = "", client: str = "") -> None:
        try:
            real = Path(path).resolve()
        except OSError:
            return
        if not real.is_relative_to(self.inbox):
            return
        with self.lock:
            self.ftp_done[str(real)] = {"account": account, "client": client}

    # ------------------------------------------------------------------ scanning
    def _walk(self) -> tuple[dict[str, os.stat_result], dict[str, os.stat_result], int]:
        finals: dict[str, os.stat_result] = {}
        temps: dict[str, os.stat_result] = {}
        used = 0
        for folder, dirs, names in os.walk(self.inbox):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in names:
                path = os.path.join(folder, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not statmod.S_ISREG(st.st_mode):
                    continue
                used += st.st_size
                if is_temp(name):
                    temps[path] = st
                elif name.lower().endswith(LIBRARY_EXTENSIONS):
                    finals[path] = st
        return finals, temps, used

    def scan(self) -> list[dict[str, Any]]:
        """One pass. Returns the records that became complete (and were processed) in this pass."""
        now = self.clock()
        settings = self.settings()
        quiet = float(settings.get("quiet_s", 60))
        finals, temps, used = self._walk()
        processed = []
        with self.lock:
            self.used = used
            vanished_temps = {path: info for path, info in self.temps.items() if path not in temps}
            for path, st in finals.items():
                record = self.files.get(path)
                signature = (st.st_size, st.st_mtime, st.st_ctime)  # ctime: writes after a sticky mtime (SMB)
                if record is None or record["state"] == "moved":
                    renamed = any(os.path.dirname(t) == os.path.dirname(path) and owner == os.path.basename(path)
                                  and size == st.st_size for t, (size, owner) in vanished_temps.items())
                    record = {"path": path, "name": os.path.basename(path), "size": st.st_size, "mtime": st.st_mtime,
                              "signature": signature, "first_seen": now, "changed": now, "state": "receiving",
                              "renamed": renamed or now - st.st_mtime >= quiet, "uid": st.st_uid, "error": ""}
                    self.files[path] = record
                elif record["signature"] != signature:
                    record.update(signature=signature, size=st.st_size, mtime=st.st_mtime, changed=now,
                                  state="receiving", renamed=False)
                if record["state"] in ("conflict", "failed"):
                    continue
                if record.get("pending_target") and record.get("done"):
                    if now - record["changed"] >= RENAME_CONFIRM_S:   # not while it is being rewritten
                        self._pending_move(record)
                    continue
                ftp = self.ftp_done.pop(path, None)
                if ftp is not None:
                    record["ftp"] = ftp
                stable_for = now - record["changed"]
                if ftp is not None or (record["renamed"] and stable_for >= RENAME_CONFIRM_S) or stable_for >= quiet:
                    record["state"] = "ready"
                elif stable_for > 0:
                    record["state"] = "settling"
                if record["state"] == "ready" and not record.get("done"):
                    processed.append(self._complete(record, settings))
            for path in [p for p, r in self.files.items() if p not in finals]:
                record = self.files[path]
                if record["state"] != "moved" or now - record.get("moved_at", now) > KEEP_MOVED_S:
                    del self.files[path]
            self.temps = {path: (st.st_size, temp_owner(os.path.basename(path)) or "") for path, st in temps.items()}
        self._quota(used, settings)
        return processed

    # ------------------------------------------------------------------ completion
    def _sidecar(self, path: Path) -> tuple[dict[str, Any], str]:
        sidecar = path.with_name(path.name + SIDECAR)
        try:
            st = sidecar.lstat()
        except OSError:
            return {}, ""
        if not statmod.S_ISREG(st.st_mode):
            return {}, "sidecar ignored: not a regular file"
        try:
            if st.st_size > SIDECAR_LIMIT:
                return {}, f"sidecar ignored: larger than {SIDECAR_LIMIT // 1024} KiB"
            data = json.loads(sidecar.read_bytes()[:SIDECAR_LIMIT])
            if not isinstance(data, dict):
                return {}, "sidecar ignored: not a JSON object"
            return clean_media_meta({k: v for k, v in data.items() if k in SIDECAR_FIELDS}), ""
        except (OSError, ValueError, RecursionError) as exc:
            return {}, f"sidecar ignored: {str(exc)[:120]}"
        finally:
            sidecar.unlink(missing_ok=True)

    def _account(self, record: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None]:
        """protocol, account name, account defaults."""
        if record.get("ftp"):
            name = record["ftp"].get("account", "")
            return "FTP", name, self.account_for(name) if name else None
        try:
            owner = pwd.getpwuid(record["uid"]).pw_name
        except (KeyError, OverflowError):
            owner = ""
        if owner.startswith("siup-"):
            return "SFTP", owner[5:], self.account_for(owner)
        return "SMB or NFS", "", None

    def _complete(self, record: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
        record["done"] = True
        path = Path(record["path"])
        relative = path.relative_to(self.inbox)
        folder = relative.parts[0] if len(relative.parts) > 1 else ""
        protocol, account_name, account = self._account(record)
        meta, warning = self._sidecar(path)
        if "role" not in meta:
            role = INBOX_FOLDERS.get(folder) or (account or {}).get("default_role") or ""
            if role:
                meta["role"] = role
        if "tags" not in meta and (account or {}).get("default_tags"):
            meta["tags"] = list(account["default_tags"])
        if not meta.get("title"):
            meta["title"] = path.stem[:120]
        origin = {"kind": "upload-server", "protocol": protocol.split()[0].lower() if protocol != "SMB or NFS"
                  else "smb/nfs", "received_at": self.clock()}
        if account_name:
            origin["account"] = account_name
        if record.get("ftp", {}).get("client"):
            origin["client"] = record["ftp"]["client"]
        by = f" by {account_name}" if account_name else ""
        meta["source"] = f"Uploaded over {protocol}{by}"
        meta["origin"] = origin
        final = path
        target_id = AUTO_MOVE.get(folder) if settings.get("auto_move", True) and len(relative.parts) == 2 else None
        if target_id:
            try:
                final = self._do_move(path, target_id, path.name)
                record.update(state="moved", target=target_id, moved_to=str(final), moved_at=self.clock())
            except NameClash as exc:
                record.update(state="conflict", error=str(exc))
            except OSError as exc:
                record.update(state="failed", error=f"cannot move: {exc}")
            except FileInUse as exc:      # a running comparison decodes it: moved when it has finished
                record.update(state="in-use", pending_target=target_id, error=str(exc))
        self.store.update_media_meta(str(final.resolve()), meta)
        record["meta_title"] = meta["title"]
        record["protocol"], record["account"] = protocol, account_name
        if warning:
            record["warning"] = warning
        if self.checksums is not None and record["state"] != "in-use":   # an in-use file is hashed once moved
            self.checksums.submit(final.resolve())
        try:
            where = f" -> {record['target']}" if record.get("target") else ""
            self.store.event("info", "upload-server", "UPLOAD_RECEIVED",
                             f"Received {path.name} ({fmt_bytes(record['size'])}) over {protocol}{by}{where}")
        except Exception:
            pass
        return record

    def _pending_move(self, record: dict[str, Any]) -> None:
        """Retry an auto-move that waited for a running comparison (scan, under the lock)."""
        path, target_id = Path(record["path"]), record["pending_target"]
        try:
            final = self._do_move(path, target_id, path.name)
        except NameClash as exc:
            record.update(state="conflict", error=str(exc), pending_target=None)
            return
        except OSError as exc:
            record.update(state="failed", error=f"cannot move: {exc}", pending_target=None)
            return
        except FileInUse as exc:
            record.update(state="in-use", error=str(exc))
            return
        self._carry_meta(path, final)
        if self.checksums is not None:
            self.checksums.submit(final)
        record.update(state="moved", target=target_id, moved_to=str(final), moved_at=self.clock(), error="",
                      pending_target=None)

    def _carry_meta(self, old: Path, new: Path) -> None:
        row = self.store.media_meta(str(old))
        if row:
            fields = {k: row[k] for k in ("title", "reference", "description", "source", "role", "tags",
                                          "settings", "origin", "raw") if k in row}
            self.store.update_media_meta(str(new), fields)
            self.store.delete_capture_meta(str(old))

    def _do_move(self, path: Path, target_id: str, name: str) -> Path:
        """Move out of the inbox through the PQ queue (jobs rewritten, refused while one runs) and remember it."""
        old = path.resolve()
        mover = lambda: self._move(path, target_id, name)  # noqa: E731
        final = Path(self.relocate(old, mover) if self.relocate is not None else mover()).resolve()
        with self.lock:
            for key, value in self.moved.items():          # chains: a file moved again keeps its first name working
                if value[0] == str(old):
                    value[0] = str(final)
            self.moved[str(old)] = [str(final), self.clock()]
            if len(self.moved) > MOVED_KEEP:
                for key in sorted(self.moved, key=lambda k: self.moved[k][1])[: len(self.moved) - MOVED_KEEP]:
                    del self.moved[key]
            self._save_moved()
        return final

    def _save_moved(self) -> None:
        if self.moved_file is None:
            return
        try:
            temporary = self.moved_file.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.moved))
            temporary.replace(self.moved_file)
        except OSError as exc:
            print(f"inbox watcher: cannot save the moved-file map: {exc}")

    def moved_path(self, value: Any) -> Path | None:
        """Current path of a file that was moved out of the inbox (None when unknown or gone again)."""
        if not isinstance(value, str) or not value or "\0" in value:
            return None
        try:
            key = str(Path(value).expanduser().resolve())
        except (OSError, RuntimeError):
            return None
        with self.lock:
            entry = self.moved.get(key)
        if entry is None:
            return None
        current = Path(entry[0])
        return current if current.is_file() else None

    def _move(self, path: Path, target_id: str, name: str) -> Path:
        root = self.roots.get(target_id)
        parent = path.parent
        mode = None
        try:
            if not os.access(parent, os.W_OK):     # the inbox is closed (0555): open the folder for this move only
                mode = statmod.S_IMODE(parent.stat().st_mode)
                os.chmod(parent, mode | 0o700)
        except OSError:
            mode = None
        try:
            return finalize_file(path, root.path, name, overwrite=False, label=root.label)
        finally:
            if mode is not None:
                try:
                    os.chmod(parent, mode)
                except OSError:
                    pass

    # ------------------------------------------------------------------ API
    def list(self) -> dict[str, Any]:
        with self.lock:
            items = []
            for record in self.files.values():
                items.append({"path": record.get("moved_to") or record["path"], "name": record["name"],
                              "size": record["size"], "mtime": record["mtime"], "state": record["state"],
                              "protocol": record.get("protocol"), "account": record.get("account") or None,
                              "target": record.get("target"), "error": record.get("error") or None,
                              "warning": record.get("warning")})
        items.sort(key=lambda i: i["mtime"], reverse=True)
        return {"files": items, "used_bytes": self.used, "closed": self.closed}

    def move(self, data: Any) -> dict[str, Any]:
        """Manual pick-up of a ready/conflict/other inbox file to pq-references or pq-outputs (409 on a clash)."""
        if not isinstance(data, dict) or any(k not in ("path", "target", "name") for k in data):
            raise ValueError("send {path, target, name?}")
        target = data.get("target")
        if target not in MOVE_TARGETS:
            raise ValueError("target must be pq-references or pq-outputs")
        raw = data.get("path")
        if not isinstance(raw, str) or not raw or "\0" in raw:
            raise ValueError("path is required")
        path = Path(raw).resolve()
        if not path.is_relative_to(self.inbox) or not path.is_file() or is_temp(path.name):
            raise ValueError("the file is not in the inbox")
        with self.lock:
            record = self.files.get(str(path))
            if record is not None and record["state"] in ("receiving", "settling"):
                raise ValueError("the file is still being uploaded")
            from .uploads import safe_name
            from .pq_jobs import VIDEO_EXTENSIONS
            name = safe_name(data.get("name") or path.name, VIDEO_EXTENSIONS)
            final = self._do_move(path, target, name)       # NameClash -> 409; running comparison -> 400
            self._carry_meta(path, final)
            if record is not None:
                record.update(state="moved", target=target, moved_to=str(final), moved_at=self.clock(), error="",
                              pending_target=None)
        return {"moved": True, "path": str(final), "target": target}

    # ------------------------------------------------------------------ quota
    def _quota(self, used: int, settings: dict[str, Any]) -> None:
        quota = int(settings.get("quota_bytes", 200 << 30))
        try:
            free = self.disk_usage(self.inbox).free
        except OSError:
            return
        reason = None
        if used >= quota:
            reason = f"quota: {fmt_bytes(used)} of {fmt_bytes(quota)} used"
        elif free < MIN_FREE_BYTES + MARGIN_BYTES:
            reason = f"disk: only {fmt_bytes(free)} free"
        if self.closed and reason is None and used >= 0.9 * quota:
            reason = self.closed           # hysteresis: reopen only below 90 %
        if reason == self.closed:
            return
        # Closing: the flag first (a flag inside the inbox needs the folder still writable), then the folders;
        # opening: the folders first, then the flag.
        if reason and self.on_closed is not None:
            self.on_closed(reason)
        self._set_mode(CLOSED_MODE if reason else OPEN_MODE)
        self.closed = reason
        if not reason and self.on_closed is not None:
            self.on_closed(reason)
        try:
            self.store.event("warning" if reason else "info", "upload-server",
                             "INBOX_CLOSED" if reason else "INBOX_OPEN",
                             f"Inbox closed ({reason})" if reason else "Inbox open again")
        except Exception:
            pass

    def _set_mode(self, mode: int) -> None:
        uid = os.getuid()
        for folder, dirs, _ in os.walk(self.inbox):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            try:
                if os.stat(folder).st_uid == uid:   # folders made by SFTP accounts keep their mode (bounded overshoot)
                    os.chmod(folder, mode)
            except OSError:
                continue


__all__ = ["InboxWatcher", "is_temp", "temp_owner"]
