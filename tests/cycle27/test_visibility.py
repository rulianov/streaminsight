"""Cycle 27 W1: files uploaded for PQ are visible to the TS Analyzer (TS-family only), non-TS analysis is refused,
DELETE /api/capture honours the picture-quality in-use check, /api/files stays as it was."""
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from streamscope.app import ApiHandler
from streamscope.library import Library, LibraryRoots, pq_in_use
from streamscope.monitor import NON_TS_ANALYZE_MESSAGE, MonitorManager

TEXT = ("Transport analysis needs an MPEG-TS file (a transport stream with 188- or 192-byte packets, "
        "whatever the file extension)")


def ts_bytes(packets=10, step=188, prefix=0, junk=b""):
    return junk + b"".join(b"\0" * prefix + b"\x47" + b"\x1f\xff\x10" + b"\xff" * (step - prefix - 4)
                           for _ in range(packets))


class FakePq:
    def __init__(self):
        self.jobs = []

    def list(self):
        return self.jobs


TS_KEYS = {"cap", "up", "ref_ts", "out_ts", "in_ts"}


class VisibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        config = self.root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(self.root / "captures"), "pq_dir": str(self.root / "pq"),
                                      "database": str(self.root / "db" / "t.db"), "streams": []}))
        self.manager = MonitorManager(config)
        self.roots = LibraryRoots(self.manager, self.root / "pq")
        self.roots.ensure()
        self.library = Library(self.manager, self.roots)
        self.pq = FakePq()
        self.library.in_use.append(pq_in_use(self.pq))
        self.files = {}
        for key, rel in [("cap", "captures/rec.ts"), ("up", "captures/uploads/up.ts"),
                         ("ref_ts", "pq/references/ref.ts"), ("out_ts", "pq/outputs/out.m2ts"),
                         ("out_mxf", "pq/outputs/clip.mxf"), ("out_mp4", "pq/outputs/enc.mp4"),
                         ("in_ts", "pq/inbox/in.ts")]:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(ts_bytes() if key in TS_KEYS else b"\0\0\0\x20ftypisom" + b"x" * 3000)
            self.files[key] = path.resolve()

    def tearDown(self):
        self.manager.store.db.close()
        self.tmp.cleanup()

    def test_ts_kind_includes_pq_and_inbox_ts_but_never_non_ts(self):
        by = {i["name"]: i for i in self.library.list()["files"]}
        for name in ("ref.ts", "out.m2ts", "rec.ts", "up.ts", "in.ts"):
            self.assertTrue(by[name]["kinds"]["ts"], name)
        for name in ("clip.mxf", "enc.mp4"):
            self.assertFalse(by[name]["kinds"]["ts"], name)
        self.assertTrue(by["in.ts"]["kinds"]["pq"])
        self.assertEqual(sorted(i["name"] for i in self.library.list(kind="ts")["files"]),
                         ["in.ts", "out.m2ts", "rec.ts", "ref.ts", "up.ts"])
        self.assertEqual({r["id"]: r["kinds"]["ts"] for r in self.library.list()["roots"]},
                         {"captures": True, "uploads": True, "pq-references": True, "pq-outputs": True,
                          "pq-inbox": True})

    def test_any_extension_ts_in_pq_roots(self):
        for rel in ("pq/outputs/stream.bin", "pq/outputs/noext", "pq/references/odd.dat", "pq/inbox/in.bin"):
            (self.root / rel).write_bytes(ts_bytes(junk=b"junk" * 20))
        (self.root / "pq/outputs/fake.dat").write_bytes(b"\0\0\0\x20ftypisom" + b"x" * 3000)
        (self.root / "pq/outputs/notes.txt").write_bytes(ts_bytes())
        by = {i["name"]: i for i in self.library.list()["files"]}
        for name in ("stream.bin", "noext", "odd.dat"):
            self.assertEqual(by[name]["kinds"], {"ts": True, "pq": False}, name)
        self.assertTrue(by["in.bin"]["kinds"]["ts"])   # 2.8.2: the upload inbox is a TS Analyzer folder too
        self.assertEqual(self.manager.resolve_media(by["in.bin"]["path"]), (self.root / "pq/inbox/in.bin").resolve())
        self.assertNotIn("fake.dat", by)
        self.assertNotIn("notes.txt", by)       # known non-media extension: never sniffed
        for name in ("stream.bin", "noext", "odd.dat"):
            path = self.root / ("pq/outputs/" if name != "odd.dat" else "pq/references/") / name
            self.assertEqual(self.manager.resolve_media(str(path)), path.resolve())
        with mock.patch("streamscope.monitor.run_job", return_value={"scte35": []}):
            self.assertIsInstance(self.manager.analyze_async(str(self.root / "pq/outputs/noext")), int)
            self.assertIsInstance(self.manager.analyze_async(str(self.root / "pq/outputs/stream.bin")), int)
        with self.assertRaisesRegex(ValueError, "outside the configured media"):
            self.manager.resolve_media(str(self.root / "pq/outputs/fake.dat"))
        time.sleep(0.2)

    def test_listing_does_not_reread_cached_files(self):
        for n in range(300):
            (self.root / "pq/outputs" / f"f{n}.bin").write_bytes(ts_bytes(packets=5))
        self.library.list()
        with mock.patch("builtins.open", side_effect=AssertionError("file read")):
            start = time.perf_counter()
            listing = self.library.list(limit=10000)
            elapsed = time.perf_counter() - start
        self.assertGreaterEqual(len(listing["files"]), 300)
        self.assertLess(elapsed, 2.0)

    def test_files_listing_unchanged(self):
        names = {f["name"] for f in self.manager.list_media()}
        self.assertEqual(names, {"rec.ts", "up.ts"})

    def test_analyze_accepts_pq_ts_and_refuses_non_ts(self):
        with mock.patch("streamscope.monitor.run_job", return_value={"scte35": []}):
            for key in ("ref_ts", "out_ts", "cap", "up"):
                self.assertIsInstance(self.manager.analyze_async(str(self.files[key])), int)
            for key in ("out_mxf", "out_mp4"):
                with self.assertRaises(ValueError) as ctx:
                    self.manager.analyze_async(str(self.files[key]))
                self.assertEqual(str(ctx.exception), TEXT)
        self.assertEqual(NON_TS_ANALYZE_MESSAGE, TEXT)
        # an mp4 named .ts is refused by content
        fake = self.root / "pq" / "outputs" / "fake.ts"
        fake.write_bytes(b"\0\0\0\x20ftypisom" + b"x" * 3000)
        with self.assertRaises(ValueError):
            self.manager.analyze_async(str(fake))
        time.sleep(0.2)

    def test_http_analyze_400_and_delete_capture_in_use(self):
        class Handler(ApiHandler):
            pass

        Handler.manager, Handler.library = self.manager, self.library
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def call(method, path, body=None):
            conn.request(method, path, json.dumps(body) if body is not None else None,
                         {"Content-Type": "application/json"})
            r = conn.getresponse()
            return r.status, json.loads(r.read() or b"null")

        try:
            status, body = call("POST", "/api/analyze", {"path": str(self.files["out_mxf"])})
            self.assertEqual((status, body["error"]), (400, TEXT))
            cap = str(self.files["cap"])
            self.pq.jobs = [{"status": "queued", "reference": {"path": cap}, "output": {"path": str(self.files["up"])}}]
            status, body = call("DELETE", "/api/capture", {"path": cap})
            self.assertEqual((status, body["error"]),
                             (400, "wait for the picture-quality comparison that uses this file"))
            self.assertTrue(self.files["cap"].exists())
            self.pq.jobs[0]["status"] = "done"
            status, body = call("DELETE", "/api/capture", {"path": cap})
            self.assertEqual((status, body["deleted"]), (200, True))
            self.assertFalse(self.files["cap"].exists())
        finally:
            server.shutdown()
            conn.close()


if __name__ == "__main__":
    unittest.main()
