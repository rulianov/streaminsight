"""Cycle 32 WP2: the server checks upload content (monolith tus, design docs/design/cycle32-upload-ux.md sections 5 and 8)."""
import base64
import json
import random
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope.library import Library, LibraryRoots
from streamscope.monitor import MonitorManager
from streamscope.tsdetect import NOT_TS_MESSAGE
from streamscope.uploads import (CONTENT_CHECK, PQ_NOT_VIDEO_MESSAGE, ContentCheckedUploads, TusUploads,
                                 check_upload_head, non_media_message)

MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 4000


def metadata(**values) -> str:
    return ",".join(f"{k} {base64.b64encode(str(v).encode()).decode()}" for k, v in values.items())


def ts_data(size: int, seed: int = 1) -> bytes:
    rnd = random.Random(seed)
    return b"".join(b"\x47" + rnd.randbytes(187) for _ in range(size // 188 + 1))[:size]


def bdav_data(size: int) -> bytes:
    return b"".join(b"\x00" * 4 + b"\x47" + b"\x01" * 187 for _ in range(size // 192 + 1))[:size]


class Base(unittest.TestCase):
    service_class = ContentCheckedUploads

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        config = self.root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(self.root / "captures"), "database": str(self.root / "t.db"),
                                      "streams": []}))
        self.manager = MonitorManager(config)
        self.roots = LibraryRoots(self.manager, self.root / "pq")
        self.roots.ensure()
        self.analyzed = []
        self.tus = self.service_class(self.manager, self.roots, lambda path: self.analyzed.append(path) or 7)
        from streamscope.app import ApiHandler

        class Handler(ApiHandler):
            pass

        Handler.manager, Handler.library, Handler.tus = self.manager, Library(self.manager, self.roots), self.tus
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tus.stop()
        self.manager.store.db.close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Tus-Resumable": "1.0.0", **(headers or {})}
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, json.loads(data) if data else None

    def create(self, length, **meta):
        status, headers, body = self.request("POST", "/v1/uploads", headers={
            "Upload-Length": str(length), "Upload-Metadata": metadata(**meta)})
        return status, headers.get("location"), body

    def new(self, length, **meta):
        status, location, body = self.create(length, **meta)
        self.assertEqual(status, 201, body)
        return location

    def patch(self, location, offset, data):
        return self.request("PATCH", location, data, {"Upload-Offset": str(offset),
                                                      "Content-Type": "application/offset+octet-stream"})

    def staged(self):
        return list(self.tus.staging.glob("*.part"))


class ContentCheckTest(Base):
    def test_options_announces_the_content_check(self):
        status, headers, _ = self.request("OPTIONS", "/v1/uploads")
        self.assertEqual((status, headers["x-si-content-check"], headers["tus-max-size"]), (204, "ts-head", str(2 << 40)))
        self.assertIn("x-si-targets", headers)

    def test_non_media_names_are_refused_at_creation(self):
        for target in ("uploads", "pq-references", "pq-inbox"):
            for name in ("notes.txt", "A.JSON", "dir/x.csv"):
                status, _, body = self.create(5000, filename=name, target=target)
                self.assertEqual((status, body["error"]), (400, f"“{name.rsplit('/', 1)[-1]}” is not a video file"))
        self.assertEqual(self.staged(), [])

    def test_other_name_rules_are_unchanged(self):
        self.assertEqual(self.create(5, filename="../.hidden.ts")[0], 400)
        status, _, body = self.create(5, filename="x.part")
        self.assertEqual((status, body["error"]), (400, "unsupported capture file name"))
        self.assertEqual(self.create(5, target="elsewhere", filename="a.ts")[0], 400)
        self.assertEqual(self.create(5)[0], 400)                                       # no filename

    def test_mp4_named_ts_is_refused_after_the_first_2_kb(self):
        location = self.new(100_000, filename="clip.ts")
        status, headers, body = self.patch(location, 0, MP4)
        self.assertEqual((status, body["error"], headers.get("connection")), (415, NOT_TS_MESSAGE, "close"))
        self.assertEqual(self.staged(), [])                                            # part removed
        upload_id = location.rsplit("/", 1)[1]
        row = self.tus._row(upload_id)
        self.assertEqual((row["status"], row["error"]), ("failed", NOT_TS_MESSAGE))
        self.assertEqual(self.request("HEAD", location)[0], 410)
        self.assertFalse((self.root / "captures" / "uploads" / "clip.ts").exists())
        self.assertEqual(self.analyzed, [])

    def test_ts_bytes_with_any_name_are_stored_and_analysed(self):
        for name, data in (("dump.bin", ts_data(6000)), ("rec.tp", ts_data(6000)), ("noext", bdav_data(6000)),
                           ("a.M2T", ts_data(3000))):
            location = self.new(len(data), filename=name)
            status, headers, _ = self.patch(location, 0, data)
            self.assertEqual((status, headers["x-si-analysis-id"]), (204, "7"), name)
            self.assertEqual((self.root / "captures" / "uploads" / name).read_bytes(), data)

    def test_the_check_waits_for_the_first_2_kb(self):
        data = ts_data(10_000)
        location = self.new(len(data), filename="a.bin")
        self.assertEqual(self.patch(location, 0, data[:1000])[0], 204)
        self.assertEqual(self.patch(location, 1000, data[1000:])[0], 204)
        bad = MP4 + b"\x00" * 6000
        location = self.new(len(bad), filename="b.ts")
        self.assertEqual(self.patch(location, 0, bad[:1000])[0], 204)
        self.assertEqual(self.patch(location, 1000, bad[1000:3000])[0], 415)
        self.assertEqual(self.staged(), [])

    def test_files_shorter_than_2_kb_use_the_extension_fallback(self):
        self.assertEqual(self.patch(self.new(300, filename="s.ts"), 0, b"\x47" * 300)[0], 204)
        status, _, body = self.patch(self.new(300, filename="s.bin"), 0, b"\x47" * 300)
        self.assertEqual((status, body["error"]), (415, NOT_TS_MESSAGE))
        self.assertEqual(self.patch(self.new(300, filename="s.tp"), 0, b"\x00" * 300)[0], 204)
        # between the fallback size and 2 KB the whole file is sniffed
        data = ts_data(1000)
        self.assertEqual(self.patch(self.new(1000, filename="m.bin"), 0, data)[0], 204)

    def test_pq_video_extensions_are_unchanged(self):
        for name in ("m.mxf", "m.mov", "m.mp4"):
            location = self.new(len(MP4), filename=name, target="pq-references")
            self.assertEqual(self.patch(location, 0, MP4)[0], 204, name)

    def test_pq_other_extensions_need_a_transport_stream(self):
        data = ts_data(5000)
        self.assertEqual(self.patch(self.new(len(data), filename="dump.bin", target="pq-outputs"), 0, data)[0], 204)
        location = self.new(len(MP4), filename="junk.bin", target="pq-outputs")
        status, _, body = self.patch(location, 0, MP4)
        self.assertEqual((status, body["error"]), (415, PQ_NOT_VIDEO_MESSAGE))
        self.assertEqual(self.staged(), [])

    def test_resume_after_a_passed_check_is_not_rechecked(self):
        data = ts_data(9000)
        location = self.new(len(data), filename="r.bin")
        self.assertEqual(self.patch(location, 0, data[:4000])[0], 204)
        self.assertEqual(self.patch(location, 4000, data[4000:])[0], 204)


class HelperTest(unittest.TestCase):
    def test_check_upload_head(self):
        ts = ts_data(2048)
        self.assertIsNone(check_upload_head("uploads", "x.bin", ts))
        self.assertIsNone(check_upload_head("uploads", "x.bin", bdav_data(2048)))
        self.assertEqual(check_upload_head("uploads", "x.ts", MP4[:2048]), NOT_TS_MESSAGE)
        self.assertEqual(check_upload_head("uploads", "x.ts", b"\x00" * 2048), NOT_TS_MESSAGE)
        self.assertEqual(check_upload_head("pq-inbox", "x.bin", MP4[:2048]), PQ_NOT_VIDEO_MESSAGE)
        self.assertIsNone(check_upload_head("pq-inbox", "x.MKV", MP4[:2048]))
        self.assertIsNone(check_upload_head("pq-inbox", "x", ts))
        self.assertIsNone(check_upload_head("uploads", "x.tp", b"abc"))              # tiny: extension
        self.assertEqual(check_upload_head("uploads", "x.bin", b"abc"), NOT_TS_MESSAGE)

    def test_non_media_message(self):
        self.assertEqual(non_media_message("a/b/notes.TXT"), "“notes.TXT” is not a video file")
        for ok in ("a.ts", "a.bin", "noext", "a.mxf", None, 5):
            self.assertIsNone(non_media_message(ok))
        self.assertEqual(CONTENT_CHECK, "ts-head")


class BaseClassUnchangedTest(Base):
    """The identity-pinned TusUploads keeps the name rules and does no content check (old behaviour)."""
    service_class = TusUploads

    def test_base_class(self):
        self.assertEqual(self.create(5, filename="a.mov")[0], 400)
        self.assertEqual(self.create(5, filename="a.txt")[2]["error"], "unsupported capture file name")
        self.assertNotIn("x-si-content-check", self.request("OPTIONS", "/v1/uploads")[1])
        location = self.new(len(MP4), filename="a.ts")
        self.assertEqual(self.patch(location, 0, MP4)[0], 204)


if __name__ == "__main__":
    unittest.main()
