"""Pins the reuse and the one copy (adapters.validate_deletable <- MonitorManager.delete_capture) to the baseline 1eab3b9.

Two layers: (1) source digests: if an original ever changes, the reuse assumptions must be reviewed again; (2) behaviour: the
copy raises the same errors as the real delete_capture, and the reused functions are the very same function objects."""
from __future__ import annotations

import hashlib
import inspect
import json
import tempfile
import unittest
from pathlib import Path

from streamscope import app
from streamscope.monitor import MonitorManager, clean_capture_meta
from streamscope.store import Store

from media_catalog.adapters import Catalog, validate_deletable

A = app.ApiHandler
# sha256 of inspect.getsource(...) in baseline 1eab3b9. A mismatch means the originals changed: re-check reuse and copy.
BASELINE_DIGESTS = {
    "ApiHandler._upload": ("f4cdf44095ff870a82f48068d171649999774a7f86b7000ee8cc1a5b748a3f1d", A._upload),
    "ApiHandler._serve_file": ("a43bbe9fed1b4a815cb87c6c0c25ee29731023dbab358d77a77b927bf604e573", A._serve_file),
    "ApiHandler._send": ("ce62ec10683a5edfe468cc56e4a005a8e58d9c279155976ec0b180a6c9875873", A._send),
    "ApiHandler._json": ("3cfa26bf5ee80acb22dd19d23706318586b8cc25f310a0cfbab5873f54756342", A._json),
    "ApiHandler._request_json": ("e1bbfdbb4d6864f414793c999792fe26a508ead785b8a92ec476fc1c4409a762", A._request_json),
    "ApiHandler._query": ("353ab1b1719ac60f7bdede9e2dad75f028a1542c78c8f470ff6b8ddf0dea0dbc", A._query),
    "ApiHandler._media": ("6d60b0a22b080b9301a65daa90c3d15d1245421f3030d41dafe283954a3e337b", A._media),
    "MonitorManager.list_media": ("b29733a961855332914686f209c467a837234590d2b79384fa82802967242337", MonitorManager.list_media),
    "MonitorManager.resolve_media": ("fdb487d5b2fbde1c447533cb29beda4c2d0837443a1fd01a3794e0eea8647662", MonitorManager.resolve_media),
    "MonitorManager.capture_download": ("689cb4e8e73b3e54984cebae0cd56ca602688d9531aaf9a3697686739ca0a004", MonitorManager.capture_download),
    "MonitorManager.set_capture_meta": ("e6dd360f935cf29463536130824387afb331d8b6424debe6643a587f92bfa960", MonitorManager.set_capture_meta),
    "MonitorManager.delete_capture": ("ee0cd83344520febe1447445465b3a45f87accaf7281fe5ef109bd8b5bea1e90", MonitorManager.delete_capture),
    "clean_capture_meta": ("03d5de499bbc6f7563c9e6219523052ee7bf722ec72fff64fd3e416118ad812b", clean_capture_meta),
    "Store.set_capture_meta": ("ee85f13699404521e10ed158b1c5c6a6a92bb31dbb15a8c8ab10dd3d159f43a2", Store.set_capture_meta),
    "Store.capture_meta": ("306b734e92fa9f148ed365032dbd283fc23d9d96314c4685b96d9095a1e43e8e", Store.capture_meta),
    "Store.delete_capture_meta": ("ce7f8ada3909b70e2b9de6c0635ba33c6a6d27a96773deb0c97e55cf52a1ed48", Store.delete_capture_meta),
}


def legacy_manager(tmp: Path, extra: dict | None = None) -> MonitorManager:
    """A real MonitorManager (not started) with a SQLite store, on tmp/{captures,uploads}."""
    (tmp / "captures").mkdir(parents=True, exist_ok=True)
    (tmp / "uploads").mkdir(parents=True, exist_ok=True)
    config = {"capture_dir": str(tmp / "captures"), "upload_dir": str(tmp / "uploads"), "cache_dir": str(tmp / "cache"),
              "database": str(tmp / "streamscope.db"), "streams": [], "media_dirs": [], **(extra or {})}
    (tmp / "config.json").write_text(json.dumps(config))
    return MonitorManager(tmp / "config.json")


class DigestTest(unittest.TestCase):
    def test_originals_are_unchanged_in_the_baseline(self):
        for name, (digest, func) in BASELINE_DIGESTS.items():
            got = hashlib.sha256(inspect.getsource(func).encode()).hexdigest()
            self.assertEqual(got, digest, f"{name} changed in the installed streamscope; review the reuse / copy")

    def test_constants(self):
        self.assertEqual(MonitorManager.MEDIA_EXTENSIONS, (".ts", ".mpg", ".mpeg", ".m2ts", ".mts", ".trp"))
        self.assertEqual(app.MAX_UPLOAD_BYTES, 50 << 30)
        self.assertEqual(Catalog.MEDIA_EXTENSIONS, MonitorManager.MEDIA_EXTENSIONS)

    def test_catalog_reuses_the_originals_unbound(self):
        for name in ("resolve_media", "list_media", "capture_download", "set_capture_meta"):
            self.assertIs(getattr(Catalog, name), getattr(MonitorManager, name), name)

    def test_handler_reuses_not_overrides_the_pinned_helpers(self):
        from media_catalog.api import build, make_handler
        from media_catalog.config import Config
        cfg = Config.from_env({"CAT_DB_URL": "x"})
        handler = make_handler(build(cfg, None))
        for name in ("_upload", "_serve_file", "_send", "_json", "_query", "_media"):
            self.assertIs(getattr(handler, name), getattr(app.ApiHandler, name), name)
        self.assertIs(handler.manager.__class__, Catalog)


class ValidateDeletableTest(unittest.TestCase):
    """The copied validation raises the very same errors as MonitorManager.delete_capture (which then needs a recorder-free manager)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-id-")).resolve()
        self.m = legacy_manager(self.tmp)
        (self.tmp / "captures" / "a.ts").write_bytes(b"x" * 188)
        (self.tmp / "captures" / "notes.txt").write_text("n")
        (self.tmp / "captures" / "sub").mkdir()
        (self.tmp / "captures" / "sub" / "n.ts").write_bytes(b"x")
        (self.tmp / "uploads" / "u.ts").write_bytes(b"x")
        (self.tmp / "captures" / "link.ts").symlink_to(self.tmp / "captures" / "a.ts")
        (self.tmp / "captures" / "out.ts").symlink_to(self.tmp / "config.json")
        (self.tmp / "captures" / "dir.ts").mkdir()

    def test_same_errors(self):
        cases = ["captures/a.ts", "captures/notes.txt", "captures/sub/n.ts", "uploads/u.ts", "captures/link.ts",
                 "captures/out.ts", "captures/dir.ts", "captures/missing.ts", "captures/../config.json", "relative.ts", "",
                 "/etc/hostname", "captures/A.TS"]
        for case in cases:
            path = str(self.tmp / case) if case and not case.startswith(("/", "relative")) else case
            if case == "captures/A.TS":
                (self.tmp / "captures" / "A.TS").write_bytes(b"x")
            copy_catalog = Catalog.__new__(Catalog)
            copy_catalog.capture_dir = self.m.capture_dir
            try:
                got = ("ok", str(validate_deletable(copy_catalog, path)))
            except Exception as exc:                  # noqa: BLE001 - compare type and text
                got = (type(exc).__name__, str(exc))
            try:
                # The real method validates first, then unlinks; run it on a scratch copy so the tree stays intact.
                want = ("ok", None)
                self.m.delete_capture(path)
                want = ("ok", str(Path(path).resolve()))
            except Exception as exc:                  # noqa: BLE001
                want = (type(exc).__name__, str(exc))
            if got[0] == "ok":
                self.assertEqual(want[0], "ok", case)
                self.assertEqual(got[1], want[1], case)
                (self.tmp / "captures" / Path(path).name).write_bytes(b"x" * 188)      # restore
            else:
                self.assertEqual(got, want, case)

    def test_validation_source_is_a_prefix_of_the_original(self):
        """The copied lines are still in delete_capture: if its validation changes, the digest test fails first, this explains why."""
        original = inspect.getsource(MonitorManager.delete_capture)
        for line in ("requested = Path(path).expanduser()", "file_path = requested.resolve()",
                     "if requested.is_symlink() or file_path.parent != self.capture_dir.resolve():",
                     '"only files directly inside the capture directory can be deleted"',
                     '"capture file does not exist or is not a transport stream"'):
            self.assertIn(line, original)


if __name__ == "__main__":
    unittest.main()
