"""Pins the reuse and the copies to the streamscope code the image installs (the repository's src/; the
tests run against whatever streamscope is importable).

Two layers: (1) source digests: if an original ever changes, the reuse assumptions must be reviewed again; (2) behaviour: the
copy raises the same errors as the real delete_capture, and the reused functions are the very same function objects.
1.2.0 (cycle 20 W1c) adds the library, the extended metadata validation, the tus helpers it reuses, and the originals that
PgStore (media_meta / update_media_meta / bulk_media_meta) and TusService (targets, create, finalise, room) re-implement:
a changed digest there means the PostgreSQL / lease-based port must be compared with the new original again."""
from __future__ import annotations

import hashlib
import inspect
import json
import tempfile
import unittest
from pathlib import Path

from streamscope import app
from streamscope.library import Library, LibraryRoots, Root, public_meta
from streamscope.monitor import MonitorManager, clean_capture_meta, clean_media_meta, clean_media_tags
from streamscope.store import Store
from streamscope.uploads import Checksums, Target, TusUploads, check_space, finalize_file, fmt_bytes, safe_name

from media_catalog.adapters import Catalog, validate_deletable

A = app.ApiHandler
# sha256 of inspect.getsource(...) of the shared code (src/). A mismatch means the originals changed: re-check reuse and copy.
# cycle 27: Library and LibraryRoots re-pinned after reading the diff (TS recognised by content in the TS roots; pq/references and pq/outputs are TS roots).
# 2.8.2: LibraryRoots re-pinned: pq/inbox is a TS root too (files in inbox/other are never moved away).
BASELINE_DIGESTS = {
    "ApiHandler._upload": ("f4cdf44095ff870a82f48068d171649999774a7f86b7000ee8cc1a5b748a3f1d", A._upload),
    "ApiHandler._serve_file": ("d0f7bbdd19296a6c5c0cd789d6b89bbb7ef32d3ae1228d317d93a61969ce68ec", A._serve_file),
    "ApiHandler._send": ("ce62ec10683a5edfe468cc56e4a005a8e58d9c279155976ec0b180a6c9875873", A._send),
    # cycle 23 W3: gzip of large bodies (catalog bodies are unchanged unless the client asks for gzip)
    "ApiHandler._json": ("26779b35d13ce3482d393d63df595c1c90f99de6e320759e75218ea02ef4ce58", A._json),
    "ApiHandler._request_json": ("e1bbfdbb4d6864f414793c999792fe26a508ead785b8a92ec476fc1c4409a762", A._request_json),
    "ApiHandler._query": ("353ab1b1719ac60f7bdede9e2dad75f028a1542c78c8f470ff6b8ddf0dea0dbc", A._query),
    "ApiHandler._media": ("587d712f35840e1687e427ceadf5172f66b057a21dcfbc495e52dd7d6c3f24af", A._media),   # cycle 21: inbox moved-map fallback (no Handler.inbox here)
    "MonitorManager.list_media": ("b29733a961855332914686f209c467a837234590d2b79384fa82802967242337", MonitorManager.list_media),
    # cycle 21 W2 + W9: also PQ references/outputs/inbox (settings["pq_dir"], which Catalog sets)
    "MonitorManager.resolve_media": ("b9cdafa5bf473e7a8af718a5b47914529b8c51153ef594aff2a01f4b030794e2", MonitorManager.resolve_media),
    "MonitorManager.capture_download": ("689cb4e8e73b3e54984cebae0cd56ca602688d9531aaf9a3697686739ca0a004", MonitorManager.capture_download),
    "MonitorManager.set_capture_meta": ("e6dd360f935cf29463536130824387afb331d8b6424debe6643a587f92bfa960", MonitorManager.set_capture_meta),
    "MonitorManager.delete_capture": ("ee0cd83344520febe1447445465b3a45f87accaf7281fe5ef109bd8b5bea1e90", MonitorManager.delete_capture),
    "clean_capture_meta": ("03d5de499bbc6f7563c9e6219523052ee7bf722ec72fff64fd3e416118ad812b", clean_capture_meta),
    "Store.set_capture_meta": ("ee85f13699404521e10ed158b1c5c6a6a92bb31dbb15a8c8ab10dd3d159f43a2", Store.set_capture_meta),
    # cycle 20 W1: rows carry the extended columns (PgStore.capture_meta returns the same keys, order and types)
    "Store.capture_meta": ("d4fa201065a206ac11be7f55fe045686f397790d073954ae4dc535405e8e01d4", Store.capture_meta),
    "Store.delete_capture_meta": ("ce7f8ada3909b70e2b9de6c0635ba33c6a6d27a96773deb0c97e55cf52a1ed48", Store.delete_capture_meta),
    # ---- 1.2.0: reused unchanged
    "Library": ("4732c2bb81085024230ce82648f5c2de184f4d6c1db892291c0b4c0773d38d72", Library),
    "LibraryRoots": ("cab6ea848b06223255160adcc034775f2ef83d8ffd8ffc1809cffd0f243c97b5", LibraryRoots),
    "Root": ("89e05e24203d1274932232fe23ac759a435a2a738db128ad97e56b82e6a2e4fd", Root),
    "public_meta": ("c32290a112d8181fabfc9ffdcc757370ec2ea669f23fbc4bd44b1a54d76b6404", public_meta),
    "clean_media_meta": ("d9d567f6fd4a308cd0df464ef856bdaf4c3a78d1e7b12366f46bd2d7e29d3388", clean_media_meta),
    "clean_media_tags": ("c4b8ad3e1acb364ed2b981859ede0dd66b106487fdb43884f2464e1ec756c43b", clean_media_tags),
    "safe_name": ("0d211df578b44b9659b4d4a2e6237a5525daa6daf43c0ee0b10a3e98c5ef3aac", safe_name),
    "check_space": ("5db35d19551a807189983a4d9db9d34b5503536363f378905e89c67d5b60e885", check_space),
    "finalize_file": ("dfb6491b1e777902eacaf78a05aa71b5577bd260faa226e936533a06ff4cd186", finalize_file),
    "fmt_bytes": ("87ff9553b85bf4794e6755d7c2a6271f516c5e03154335858e98864e8f310371", fmt_bytes),
    "Checksums": ("8c575687ca661f702b644b1e6aef8f681e630a99ae06941c4f8744d085b52bea", Checksums),
    "Target": ("ede3d8c3477c059b188963f0a93c5961c32310746dc3278e0eabab3d1da74d2f", Target),
    # ---- 1.2.0: re-implemented on PostgreSQL / with leases (behaviour compared in test_library.py and test_tus.py)
    "Store._meta_row": ("bb55386e92de87af6fb6c017f5eb23150a71ab56bace492b68293b7c8b80de4c", Store._meta_row),
    "Store.media_meta": ("ffd6aa7c9316f5116ba96578b5f3f8000d6e8000006b1818f7b405f0505ba254", Store.media_meta),
    "Store.update_media_meta": ("d10abf61a85b131c70e1718844e97fd88119efb5a578ba2e97289a670e1b4fb7", Store.update_media_meta),
    "Store.bulk_media_meta": ("1646e063b04a4686fff8a11e360ed386b7be14b581f352d8a9450c021fc43356", Store.bulk_media_meta),
    "TusUploads.__init__": ("2deb8695601d89e7b7b9cb1e8157579385daaeaa67094b1179eb26f07eab35d2", TusUploads.__init__),
    "TusUploads.create": ("35e5f923777102c60e638a64344070538c4ce0fef71ff823a47fa68e786ea2dd", TusUploads.create),
    "TusUploads._target_dir": ("9cc62212bcafcbd2d6bf18493d1b0fa7c85196a571246cec3daa851644b87f8d", TusUploads._target_dir),
    "TusUploads._check_room": ("cb80afbfcc92fd878fd365b3548833c310d3ffaa39c2b210571ce2062e337cbd", TusUploads._check_room),
    "TusUploads._finalise": ("5e6cbe19c1e31d39124e9e9ff77c9aa26cc06f7640fbf5e295574bbac46b4fbb", TusUploads._finalise),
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

    def test_library_is_the_monolith_class_with_http_in_use_checks(self):
        from media_catalog.api import build
        from media_catalog.config import Config
        app_ = build(Config.from_env({"CAT_DB_URL": "x", "CAT_MEDIA_MOUNT": "/tmp/cat-ident"}), None)
        self.assertIs(type(app_.library), Library)
        self.assertIs(type(app_.library.roots), LibraryRoots)
        self.assertNotIn(Library._ts_in_use, [getattr(c, "__func__", c) for c in app_.library.in_use])
        self.assertEqual([r.id for r in app_.library.roots.roots],
                         ["captures", "uploads", "pq-references", "pq-outputs", "pq-inbox"])

    def test_store_columns_equal_the_monolith(self):
        from media_catalog import store as pg
        self.assertEqual(pg.MEDIA_COLUMNS, tuple(Store.MEDIA_META_COLUMNS))
        self.assertEqual(pg.MEDIA_FIELDS, Store.MEDIA_META_FIELDS)
        self.assertEqual(pg.MEDIA_JSON, Store.MEDIA_META_JSON)

    def test_tus_targets_equal_the_monolith(self):
        from media_catalog.adapters import Catalog as Cat
        from media_catalog.config import Config
        from media_catalog.tus import TusService
        tmp = Path(tempfile.mkdtemp(prefix="cat-id-tus-")).resolve()
        cfg = Config.from_env({"CAT_DB_URL": "x", "CAT_MEDIA_MOUNT": str(tmp)})
        ours = TusService(cfg, None, Cat(cfg, None)).targets
        m = legacy_manager(tmp, {"pq_dir": str(tmp / "pq"), "staging_dir": str(tmp / ".staging")})
        theirs = TusUploads(m, LibraryRoots(m, tmp / "pq")).targets
        self.assertEqual(list(ours), list(theirs))
        for key in ours:
            a, b = ours[key], theirs[key]
            self.assertEqual((a.label, a.directory.resolve(), a.extensions, a.overwrite, a.max_bytes, a.analyze),
                             (b.label, b.directory.resolve(), b.extensions, b.overwrite, b.max_bytes, b.analyze), key)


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
