"""Thin adapters that let the UNMODIFIED streamscope media-library code run on a shared NFS volume and PostgreSQL.

Reused as-is (called unbound, never copied): ApiHandler._upload / _serve_file / _send / _json / _request_json / _query,
MonitorManager.list_media / resolve_media / capture_download / set_capture_meta, clean_capture_meta, MEDIA_EXTENSIONS and
app.MAX_UPLOAD_BYTES. They only touch plain attributes (`media_roots`, `capture_dir`, `upload_dir`, `cache_dir`, `settings`,
`store.capture_meta / set_capture_meta`, `analyze_async`), which `Catalog` supplies.

1.2.0 (cycle 20 W1c) also reuses, unchanged: the library (`streamscope.library.Library` and `LibraryRoots`, instantiated on
this duck-typed manager; only its in-use checkers are replaced by the HTTP ones), `clean_media_meta` / `clean_media_tags`
and the tus staging helpers of `streamscope.uploads` (`safe_name`, `check_space`, `finalize_file`, `Checksums`, ...).
`PgMetaStore` implements the monolith's `Store.media_meta / update_media_meta / bulk_media_meta` on PostgreSQL.

Copied (tests/test_identity.py pins the copies to the originals by behaviour and by source digest):
  validate_deletable()  <- MonitorManager.delete_capture, the validation half; the locking half cannot be
                           reused (it locks in-process recorder workers), the unlink is delegated to legacy-core.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from streamscope.app import MAX_UPLOAD_BYTES  # noqa: F401  (re-exported for the pinning tests)
from streamscope.library import Library, LibraryRoots
from streamscope.monitor import MonitorManager, clean_capture_meta, clean_media_meta, clean_media_tags  # noqa: F401

from .config import Config

UPLOADED_SOURCE = "Uploaded file"
# The user-editable fields (clean_media_meta) that are written through to legacy-core >= 0.16.0 (PUT /api/library/meta).
EDITABLE = ("title", "reference", "description", "role", "tags", "settings", "raw")


def editable(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in EDITABLE if key in row}


class PgMetaStore:
    """What list_media / _upload / set_capture_meta / Library / Checksums call on `manager.store`, backed by PostgreSQL, plus
    the write-through hook (`write_through(path, editable fields of the stored row)`)."""

    def __init__(self, store: Any, write_through: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.pg, self.write_through = store, write_through

    def _through(self, path: str, row: dict[str, Any] | None) -> None:
        if self.write_through is not None and row:
            self.write_through(path, editable(row))

    def capture_meta(self) -> dict[str, dict[str, Any]]:
        return self.pg.capture_meta()

    def set_capture_meta(self, path: str, title: str, reference: str, description: str,
                         source: str | None = None) -> dict[str, Any]:
        row = self.pg.set_capture_meta(path, title, reference, description, source)
        self._through(path, row or {"title": title, "reference": reference, "description": description})
        return row

    def delete_capture_meta(self, path: str) -> None:
        self.pg.delete_capture_meta(path)

    # ---- cycle 20 W1c: Store.media_meta / update_media_meta / bulk_media_meta
    def media_meta(self, path: str) -> dict[str, Any] | None:
        return self.pg.media_meta(path)

    def update_media_meta(self, path: str, fields: dict[str, Any]) -> dict[str, Any]:
        row = self.pg.update_media_meta(path, fields)
        if set(fields) & set(EDITABLE):            # checksums and origin-only updates are not written through
            self._through(path, row)
        return row

    def bulk_media_meta(self, paths: list[str], set_fields: dict[str, Any] | None = None,
                        tags_add: list[str] | None = None, tags_remove: list[str] | None = None) -> int:
        count = self.pg.bulk_media_meta(paths, set_fields, tags_add, tags_remove)
        if self.write_through is not None:
            for path in dict.fromkeys(paths):
                self._through(path, self.pg.media_meta(path))
        return count

    def analysis(self, _analysis_id: Any) -> None:     # Library._ts_in_use is replaced; kept so a stray call cannot fail
        return None


class Catalog:
    """Duck-typed MonitorManager: exactly the attributes the reused functions touch."""
    MEDIA_EXTENSIONS = MonitorManager.MEDIA_EXTENSIONS
    resolve_media = MonitorManager.resolve_media
    list_media = MonitorManager.list_media
    capture_download = MonitorManager.capture_download
    set_capture_meta = MonitorManager.set_capture_meta

    def __init__(self, cfg: Config, store: Any, analyzer: Any = None) -> None:
        self.capture_dir, self.upload_dir = Path(cfg.capture_dir), Path(cfg.upload_dir)
        self.cache_dir = Path(cfg.mount) / "cache"      # absent on si-media; list_media only uses it to exclude a subtree
        self.media_roots = [p.resolve() for p in (self.capture_dir, self.upload_dir, *map(Path, cfg.media_dirs))]
        # resolve_media (cycle 21) also reads pq_dir: PQ references and outputs are readable media.
        self.settings: dict[str, Any] = {"access_log": False, "max_upload_bytes": cfg.max_upload_bytes,
                                         "media_dirs": list(cfg.media_dirs), "pq_dir": cfg.pq_dir or f"{cfg.mount}/pq",
                                         "max_pq_upload_bytes": cfg.max_pq_upload_bytes,
                                         "upload_quota_bytes": dict(cfg.upload_quotas or {})}
        self.store = store
        self.analyzer = analyzer
        # What Library touches besides the above: no recorder workers and no in-process analyses here (the in-use
        # checks go to the owners over HTTP), one lock that serialises library deletes in this pod.
        self.workers: dict[str, Any] = {}
        self.progress: dict[str, Any] = {}
        self.lock = threading.Lock()

    def analyze_async(self, path: str | Path) -> int | None:
        """POST CAT_ANALYZE_URL {"path"}: the analysis runs wherever /api/analyze is routed (legacy-core, later ts-analysis)."""
        if self.analyzer is None:
            return None
        return self.analyzer.start(str(self.resolve_media(path)))

    def root_name(self, root: str | Path) -> str:
        root = Path(root)
        if root == self.capture_dir.resolve():
            return "captures"
        if root == self.upload_dir.resolve():
            return "uploads"
        return root.name or str(root)


def build_library(catalog: Catalog, pq_dir: str | Path,
                  in_use: list[Callable[[Path], str | None]] | None = None) -> Library:
    """The monolith's Library on the duck-typed manager. `in_use` replaces Library._ts_in_use (recorders and analyses
    live in other pods here)."""
    roots = LibraryRoots(catalog, Path(pq_dir))
    library = Library(catalog, roots)
    library.in_use = list(in_use or [])
    return library


def validate_deletable(manager: Any, path: str | Path) -> Path:
    """VERBATIM copy of the validation in MonitorManager.delete_capture. Returns the resolved file path."""
    requested = Path(path).expanduser()
    file_path = requested.resolve()
    if requested.is_symlink() or file_path.parent != manager.capture_dir.resolve():
        raise ValueError("only files directly inside the capture directory can be deleted")
    if file_path.suffix.lower() not in manager.MEDIA_EXTENSIONS or not file_path.is_file():
        raise ValueError("capture file does not exist or is not a transport stream")
    return file_path
