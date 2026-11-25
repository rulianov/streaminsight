"""Unified media library (cycle 20 W1, design docs/cycle20-pq-library-ingest-reports.md sections 2 and 3).

One listing over every root (captures, uploads, extra media folders, pq/references, pq/outputs, pq/inbox) with the
shared metadata of `capture_meta` (keyed by the resolved absolute path), effective roles, facets and safe deletes.
Pure stdlib; the HTTP routes live in app.py (`/api/library*`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .monitor import MIN_FREE_BYTES, MonitorManager, clean_media_meta, clean_media_tags
from .pq_jobs import VIDEO_EXTENSIONS
from .tsdetect import is_mpegts

TS_EXTENSIONS = MonitorManager.MEDIA_EXTENSIONS
LIBRARY_EXTENSIONS = tuple(dict.fromkeys((*VIDEO_EXTENSIONS, *TS_EXTENSIONS)))
# Never sniffed for transport-stream content (cycle 27: any other extension is read once, then cached by size/mtime).
NON_MEDIA_EXTENSIONS = frozenset({".txt", ".json", ".log", ".pcap", ".pcapng", ".xml", ".csv", ".md", ".html", ".htm",
                                  ".xlsx", ".xls", ".pdf", ".zip", ".gz", ".sha256", ".md5", ".sig", ".db", ".sqlite",
                                  ".jpg", ".jpeg", ".png", ".gif", ".yml", ".yaml", ".ini", ".cfg", ".srt", ".vtt"})
INBOX_FOLDERS = {"references": "reference", "encodes": "encode", "other": "other"}
MAX_LIMIT = 10000
DEFAULT_LIMIT = 3000
MAX_BULK = 500
SCAN_CAP = 50000
EDITABLE = ("title", "reference", "description", "role", "tags", "settings", "raw")
# Defaults of a file that has no capture_meta row yet.
EMPTY_META = {"title": "", "reference": "", "description": "", "source": "", "role": "", "tags": [], "settings": [],
              "raw": {}, "origin": {}, "sha256": "", "sha256_size": 0, "sha256_mtime": 0.0, "created": None,
              "updated": None}


@dataclass
class Root:
    id: str
    label: str
    path: Path
    kind: str = "local"                  # local | inbox | inplace
    ts: bool = True                      # files here can be opened by TS Analyzer (MonitorManager.media_roots)
    pq: bool = True                      # files here can be compared (PqJobs roots)
    writable: bool = False               # the library may delete files here (DELETE /api/library/file)
    default_role: str = ""
    upload_targets: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        hint = str(self.path)
        if self.kind == "inbox":
            hint = f"Copy files into {self.path}/references, /encodes or /other on the server"
        return {"id": self.id, "label": self.label, "path": str(self.path), "kind": self.kind,
                "writable": self.writable, "upload_targets": self.upload_targets, "hint": hint,
                "kinds": {"ts": self.ts, "pq": self.pq}, "default_role": self.default_role}


class LibraryRoots:
    """The roots of the library in one runtime. pq/references and pq/outputs are TS roots (cycle 27: a TS-family file there is
    listed for the TS Analyzer too); pq/inbox stays ts=False (transient, moved by the inbox watcher). `extra` lets later work streams (ingest in-place sources) add roots."""

    def __init__(self, manager: MonitorManager, pq_dir: Path, extra: list[Root] | None = None) -> None:
        self.pq_dir = Path(pq_dir)
        self.inbox = self.pq_dir / "inbox"
        roots = [
            Root("captures", "Captures", manager.capture_dir, default_role="capture"),
            Root("uploads", "Uploads", manager.upload_dir, writable=True, upload_targets=["uploads"]),
            *(Root(f"media-{n}", f"Media folder {n}", Path(d), pq=False)
              for n, d in enumerate(manager.settings.get("media_dirs", []), 1)),
            Root("pq-references", "PQ references", self.pq_dir / "references", writable=True,
                 default_role="reference", upload_targets=["pq-references"]),
            Root("pq-outputs", "PQ outputs", self.pq_dir / "outputs", writable=True,
                 default_role="encode", upload_targets=["pq-outputs"]),
            Root("pq-inbox", "PQ inbox", self.inbox, kind="inbox", ts=False, writable=True,
                 upload_targets=["pq-inbox"]),
            *(extra or []),
        ]
        for root in roots:
            root.path = root.path.expanduser().resolve()
        self.roots = roots
        self.cache_dir = manager.cache_dir.expanduser().resolve()

    def ensure(self) -> None:
        for folder in ("references", "outputs", "inbox", *(f"inbox/{name}" for name in INBOX_FOLDERS)):
            (self.pq_dir / folder).mkdir(parents=True, exist_ok=True)

    def get(self, root_id: str) -> Root:
        for root in self.roots:
            if root.id == root_id:
                return root
        raise ValueError(f"unknown library location {root_id}")

    def owner(self, path: Path) -> Root | None:
        """The most specific root that contains a resolved path (uploads/ usually sits inside captures/)."""
        found = [root for root in self.roots if path.is_relative_to(root.path)]
        return max(found, key=lambda root: len(root.path.parts)) if found else None

    def effective_role(self, root: Root | None, path: Path, stored: str = "") -> str:
        if stored:
            return stored
        if root is None:
            return ""
        if root.kind == "inbox":
            parts = path.relative_to(root.path).parts
            return INBOX_FOLDERS.get(parts[0], "") if len(parts) > 1 else ""
        return root.default_role

    def excluded(self, path: Path, root: Root) -> bool:
        """Cache, hidden names (`.staging`, `.x.part`, rsync temp files) and partial uploads below the root."""
        return (path.is_relative_to(self.cache_dir)
                or any(part.startswith(".") for part in path.relative_to(root.path).parts)
                or path.name.endswith((".part", ".filepart", ".tmp")))


def public_meta(row: dict[str, Any] | None, effective_role: str, size: int | None = None,
                mtime: float | None = None) -> dict[str, Any]:
    meta = {**EMPTY_META, **(row or {})}
    meta.pop("path", None)
    meta["effective_role"] = effective_role
    meta["sha256_verified"] = bool(meta["sha256"]) and size is not None and meta["sha256_size"] == size \
        and abs(float(meta["sha256_mtime"]) - float(mtime or 0)) < 1e-3
    return meta


class Library:
    def __init__(self, manager: MonitorManager, roots: LibraryRoots) -> None:
        self.manager = manager
        self.store = manager.store
        self.roots = roots
        # Each returns a refusal text when the resolved path must not be deleted now, else None (pq jobs, uploads).
        self.in_use: list[Callable[[Path], str | None]] = [self._ts_in_use]

    # ------------------------------------------------------------------ paths
    def resolve(self, value: Any, must_exist: bool = True) -> tuple[Path, Root]:
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError("path is required")
        path = Path(value).expanduser().resolve()
        root = self.roots.owner(path)
        if root is None or self.roots.excluded(path, root):
            raise ValueError("path is outside the media library")
        if must_exist and not path.is_file():
            raise ValueError("file does not exist")
        return path, root

    # ------------------------------------------------------------------ listing
    def list(self, kind: str = "all", q: str = "", role: str = "", tag: str = "", root_id: str = "",
             limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
        if kind not in ("all", "ts", "pq"):
            raise ValueError("kind must be all, ts or pq")
        limit = max(1, min(int(limit), MAX_LIMIT))
        if root_id:
            self.roots.get(root_id)
        meta = self.store.capture_meta()
        capture_dir = self.manager.capture_dir.resolve()
        seen: set[Path] = set()
        files: list[dict[str, Any]] = []
        for root in self.roots.roots:
            if not root.path.is_dir():
                continue
            for path in root.path.rglob("*"):
                suffix = path.suffix.lower()
                sniff = suffix not in LIBRARY_EXTENSIONS
                if len(files) >= SCAN_CAP or (sniff and (not root.ts or suffix in NON_MEDIA_EXTENSIONS)):
                    continue
                try:
                    real = path.resolve()
                    stat = path.stat()
                except OSError:
                    continue
                owner = self.roots.owner(real)
                if real in seen or owner is None or not path.is_file() or self.roots.excluded(real, owner) \
                        or self.roots.excluded(path, root):
                    continue
                # cycle 27: transport streams are recognised by content, whatever the extension
                kinds = {"ts": owner.ts and is_mpegts(real), "pq": suffix in VIDEO_EXTENSIONS and owner.pq}
                if not (kinds["ts"] or kinds["pq"]) or (kind != "all" and not kinds[kind]):
                    continue
                seen.add(real)
                row = meta.get(str(real))
                effective = self.roots.effective_role(owner, real, (row or {}).get("role", ""))
                capture_deletable = not path.is_symlink() and real.parent == capture_dir \
                    and suffix in TS_EXTENSIONS
                files.append({
                    "path": str(real), "name": real.name, "size": stat.st_size, "mtime": stat.st_mtime,
                    "root": owner.id, "root_label": owner.label, "relative": str(real.relative_to(owner.path)),
                    "kinds": kinds, "meta": public_meta(row, effective, stat.st_size, stat.st_mtime),
                    "deletable": capture_deletable or (owner.writable and not path.is_symlink()),
                    "delete_api": "/api/capture" if capture_deletable else "/api/library/file" if owner.writable
                    and not path.is_symlink() else None,
                    "pcap_available": suffix in TS_EXTENSIONS and any(
                        real.with_suffix(s).is_file() for s in (".pcap", ".pcapng")),
                    "in_place": owner.kind == "inplace",
                })
        tags: dict[str, list[Any]] = {}
        roles: dict[str, int] = {}
        for item in files:
            effective = item["meta"]["effective_role"] or "none"
            roles[effective] = roles.get(effective, 0) + 1
            for value in item["meta"]["tags"]:
                tags.setdefault(value.casefold(), [value, 0])[1] += 1
        needle = (q or "").casefold().strip()
        wanted_tag = (tag or "").casefold().strip()

        def keep(item: dict[str, Any]) -> bool:
            m = item["meta"]
            if root_id and item["root"] != root_id:
                return False
            if role and (m["effective_role"] or "none") != role:
                return False
            if wanted_tag and wanted_tag not in {t.casefold() for t in m["tags"]}:
                return False
            if needle:
                text = " ".join([item["name"], item["relative"], m["title"], m["reference"], m["description"],
                                 *m["tags"], *(f"{k} {v}" for k, v in m["settings"])]).casefold()
                return needle in text
            return True

        chosen = sorted((item for item in files if keep(item)), key=lambda item: item["mtime"], reverse=True)
        return {"roots": [root.public() for root in self.roots.roots], "files": chosen[:limit],
                "facets": {"tags": sorted(tags.values(), key=lambda t: (-t[1], t[0].casefold())), "roles": roles},
                "truncated": len(chosen) > limit or len(files) >= SCAN_CAP}

    # ------------------------------------------------------------------ metadata
    def meta(self, value: Any) -> dict[str, Any] | None:
        path, root = self.resolve(value, must_exist=False)
        row = self.store.media_meta(str(path))
        if row is None:
            return None
        stat = path.stat() if path.is_file() else None
        return {"path": str(path), **public_meta(row, self.roots.effective_role(root, path, row["role"]),
                                                 stat.st_size if stat else None, stat.st_mtime if stat else None)}

    def put_meta(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError("send a JSON object")
        path, root = self.resolve(data.get("path"))
        fields = clean_media_meta({key: value for key, value in data.items() if key != "path"})
        self.store.update_media_meta(str(path), fields)
        return self.meta(str(path)) or {}

    def bulk_meta(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError("send a JSON object")
        unknown = [key for key in data if key not in ("paths", "role", "tags_add", "tags_remove")]
        if unknown:
            raise ValueError(f"unknown field {unknown[0]}")
        paths = data.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_BULK:
            raise ValueError(f"choose 1 to {MAX_BULK} files")
        resolved = [str(self.resolve(path)[0]) for path in paths]
        set_fields = clean_media_meta({"role": data["role"]}) if "role" in data else {}
        updated = self.store.bulk_media_meta(resolved, set_fields, clean_media_tags(data.get("tags_add") or []),
                                             clean_media_tags(data.get("tags_remove") or []))
        return {"updated": updated}

    def snapshot(self, value: Any) -> dict[str, Any] | None:
        """{title, role, tags, settings} of a file for a PQ job (history stays readable after a rename)."""
        try:
            path, root = self.resolve(value)
        except ValueError:
            return None
        row = self.store.media_meta(str(path)) or {}
        return {"title": row.get("title", ""), "role": self.roots.effective_role(root, path, row.get("role", "")),
                "tags": row.get("tags", []), "settings": row.get("settings", [])}

    # ------------------------------------------------------------------ delete
    def _ts_in_use(self, path: Path) -> str | None:
        for worker in list(self.manager.workers.values()):
            if worker.capture_in_use(str(path)):
                return "stop the active recording before deleting it"
        for analysis_id in list(self.manager.progress):
            analysis = self.store.analysis(analysis_id)
            if analysis and Path(analysis["path"]).resolve() == path:
                return "wait for the running analysis to finish before deleting this file"
        return None

    def delete(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, str) or not value:
            raise ValueError("path is required")
        requested = Path(value).expanduser()
        path, root = self.resolve(value)
        if requested.is_symlink():
            raise ValueError("links are not deleted; delete the file itself")
        if root.id == "captures":
            raise ValueError("delete captures from TS Analyzer (DELETE /api/capture)")
        if not root.writable:
            raise ValueError(f"files in {root.label} cannot be deleted from the library")
        if path.suffix.lower() not in LIBRARY_EXTENSIONS and not is_mpegts(path):
            raise ValueError("only media files can be deleted")
        with self.manager.lock:
            for check in self.in_use:
                refusal = check(path)
                if refusal:
                    raise ValueError(refusal)
            size = path.stat().st_size
            path.unlink()
        self.store.delete_capture_meta(str(path))
        return {"deleted": True, "path": str(path), "bytes": size}


def pq_in_use(pq: Any) -> Callable[[Path], str | None]:
    """In-use check against the picture-quality queue (queued or running jobs)."""
    def check(path: Path) -> str | None:
        for job in pq.list():
            if job.get("status") in ("queued", "running") and any(
                    Path(job[side]["path"]).resolve() == path for side in ("reference", "output")):
                return "wait for the picture-quality comparison that uses this file"
        return None
    return check


__all__ = ["Library", "LibraryRoots", "Root", "pq_in_use", "LIBRARY_EXTENSIONS", "INBOX_FOLDERS", "MIN_FREE_BYTES"]
