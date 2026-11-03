"""Thin adapters that let the UNMODIFIED streamscope media-library code run on a shared NFS volume and PostgreSQL.

Reused as-is (called unbound, never copied): ApiHandler._upload / _serve_file / _send / _json / _request_json / _query,
MonitorManager.list_media / resolve_media / capture_download / set_capture_meta, clean_capture_meta, MEDIA_EXTENSIONS and
app.MAX_UPLOAD_BYTES. They only touch plain attributes (`media_roots`, `capture_dir`, `upload_dir`, `cache_dir`, `settings`,
`store.capture_meta / set_capture_meta`, `analyze_async`), which `Catalog` supplies.

Copied (tests/test_identity.py pins the copies to the originals by behaviour and by source digest):
  validate_deletable()  <- MonitorManager.delete_capture, the validation half (lines 2273-2283); the locking half cannot be
                           reused (it locks in-process recorder workers), the unlink is delegated to legacy-core.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from streamscope.app import MAX_UPLOAD_BYTES  # noqa: F401  (re-exported for the pinning tests)
from streamscope.monitor import MonitorManager, clean_capture_meta  # noqa: F401

from .config import Config

UPLOADED_SOURCE = "Uploaded file"


class PgMetaStore:
    """What list_media / _upload / set_capture_meta call on `manager.store`, backed by PostgreSQL, plus the write-through hook."""

    def __init__(self, store: Any, write_through: Callable[[str, str, str, str], None] | None = None) -> None:
        self.pg, self.write_through = store, write_through

    def capture_meta(self) -> dict[str, dict[str, Any]]:
        return self.pg.capture_meta()

    def set_capture_meta(self, path: str, title: str, reference: str, description: str,
                         source: str | None = None) -> dict[str, Any]:
        row = self.pg.set_capture_meta(path, title, reference, description, source)
        if self.write_through is not None:
            self.write_through(path, title, reference, description)
        return row

    def delete_capture_meta(self, path: str) -> None:
        self.pg.delete_capture_meta(path)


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
        self.settings: dict[str, Any] = {"access_log": False, "max_upload_bytes": cfg.max_upload_bytes}
        self.store = store
        self.analyzer = analyzer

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


def validate_deletable(manager: Any, path: str | Path) -> Path:
    """VERBATIM copy of the validation in MonitorManager.delete_capture. Returns the resolved file path."""
    requested = Path(path).expanduser()
    file_path = requested.resolve()
    if requested.is_symlink() or file_path.parent != manager.capture_dir.resolve():
        raise ValueError("only files directly inside the capture directory can be deleted")
    if file_path.suffix.lower() not in manager.MEDIA_EXTENSIONS or not file_path.is_file():
        raise ValueError("capture file does not exist or is not a transport stream")
    return file_path
