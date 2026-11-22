"""Cycle 20 W3: tus 1.0.0 resumable uploads in the monolith (/v1/uploads) and the staging/finalize helpers."""
import base64
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from streamscope import uploads
from streamscope.library import Library, LibraryRoots
from streamscope.monitor import MonitorManager
from streamscope.uploads import NameClash, TusUploads, finalize_file, safe_name

Usage = namedtuple("Usage", "total used free")


def metadata(**values) -> str:
    return ",".join(f"{k} {base64.b64encode(str(v).encode()).decode()}" for k, v in values.items())


class TusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        config = self.root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(self.root / "captures"), "database": str(self.root / "t.db"),
                                      "streams": [], "upload_quota_bytes": {"pq-outputs": 1000}}))
        self.manager = MonitorManager(config)
        self.roots = LibraryRoots(self.manager, self.root / "pq")
        self.roots.ensure()
        self.analyzed = []
        self.tus = self._service()
        from streamscope.app import ApiHandler

        class Handler(ApiHandler):
            pass

        self.handler = Handler
        Handler.manager, Handler.library, Handler.tus = self.manager, Library(self.manager, self.roots), self.tus
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _service(self):
        def analyze(path):
            self.analyzed.append(path)
            return 7
        service = TusUploads(self.manager, self.roots, analyze)
        service.checksums.start()
        return service

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tus.stop()
        self.manager.store.db.close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None, tus=True):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = dict(headers or {})
        if tus:
            headers.setdefault("Tus-Resumable", "1.0.0")
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, dict(response.getheaders()), json.loads(data) if data else None

    def create(self, length, **meta):
        status, headers, body = self.request("POST", "/v1/uploads", headers={
            "Upload-Length": str(length), "Upload-Metadata": metadata(**meta)})
        return status, headers.get("Location"), body

    def patch(self, location, offset, data):
        return self.request("PATCH", location, data, {"Upload-Offset": str(offset),
                                                      "Content-Type": "application/offset+octet-stream"})

    def test_options_and_protocol_errors(self):
        status, headers, _ = self.request("OPTIONS", "/v1/uploads", tus=False)
        self.assertEqual((status, headers["Tus-Version"], headers["Tus-Extension"]),
                         (204, "1.0.0", "creation,expiration,termination"))
        self.assertEqual(int(headers["Tus-Max-Size"]), 2 << 40)
        self.assertEqual(self.request("POST", "/v1/uploads", headers={"Upload-Length": "5"}, tus=False)[0], 412)
        self.assertEqual(self.create(5, filename="a.mov")[0], 400)                    # TS only for "uploads"
        self.assertEqual(self.create(5, filename="a.mov", target="pq-references")[0], 201)
        self.assertEqual(self.create(5, filename="../.hidden.ts")[0], 400)
        self.assertEqual(self.create(5, filename="a.ts", target="elsewhere")[0], 400)
        self.assertEqual(self.create(5, filename="a.ts", role="boss")[0], 400)
        status, headers, _ = self.request("POST", "/v1/uploads", headers={"Upload-Length": str(51 << 30),
                                                                          "Upload-Metadata": metadata(filename="a.ts")})
        self.assertEqual((status, headers["Tus-Max-Size"]), (413, str(50 << 30)))
        self.assertEqual(self.request("HEAD", "/v1/uploads/00000000-0000-4000-8000-000000000000")[0], 404)

    def test_upload_in_chunks_with_resume_after_restart(self):
        data = os.urandom(300_000)
        status, location, body = self.create(len(data), filename="clip.ts", title="Clip", tags=json.dumps(["ladder"]),
                                             settings=json.dumps([["encoder", "x264"]]))
        self.assertEqual((status, body["target"]), (201, "uploads"))
        self.assertEqual(self.patch(location, 0, data[:100_000])[0], 204)
        self.assertEqual(self.patch(location, 5, data[5:10])[0], 409)                  # wrong offset
        status, headers, _ = self.request("HEAD", location)
        self.assertEqual((status, headers["Upload-Offset"], headers["Upload-Length"]), (200, "100000", "300000"))
        # A client that dies mid-request: the bytes that arrived are kept.
        sock = socket.create_connection(("127.0.0.1", self.server.server_port))
        sock.sendall((f"PATCH {location} HTTP/1.1\r\nHost: x\r\nTus-Resumable: 1.0.0\r\nUpload-Offset: 100000\r\n"
                      f"Content-Type: application/offset+octet-stream\r\nContent-Length: 200000\r\n\r\n").encode()
                     + data[100_000:150_000])
        sock.close()
        for _ in range(50):
            offset = int(self.request("HEAD", location)[1]["Upload-Offset"])
            if offset == 150_000 and not self.tus._lock(location.rsplit("/", 1)[1]).locked():
                break
            time.sleep(0.1)
        self.assertEqual(offset, 150_000)
        # Service restart: the in-memory hash is lost, the part file is not.
        self.tus.stop()
        self.tus = self.handler.tus = self._service()
        status, headers, _ = self.patch(location, 150_000, data[150_000:])
        self.assertEqual(status, 204)
        final = self.root / "captures" / "uploads" / "clip.ts"
        self.assertEqual(headers["X-SI-Path"], str(final))
        self.assertEqual(headers["X-SI-Analysis-Id"], "7")
        self.assertEqual(final.read_bytes(), data)
        self.assertEqual(self.analyzed, [final])
        for _ in range(50):
            meta = self.manager.store.media_meta(str(final))
            if meta["sha256"]:
                break
            time.sleep(0.1)
        self.assertEqual(meta["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual((meta["title"], meta["tags"], meta["settings"], meta["source"], meta["origin"]["kind"]),
                         ("Clip", ["ladder"], [["encoder", "x264"]], "Uploaded file", "upload"))
        info = self.request("GET", location)[2]
        self.assertEqual((info["status"], info["path"], info["offset"]), ("complete", str(final), len(data)))
        self.assertEqual(self.patch(location, len(data), b"")[0], 204)
        self.assertEqual(self.tus.staging, self.root / ".staging")
        self.assertEqual(list(self.tus.staging.glob("*.part")), [])

    def test_hash_while_receiving_and_pq_target_never_overwrites(self):
        data = os.urandom(1000)
        status, location, _ = self.create(len(data), filename="enc.mp4", target="pq-inbox", role="encode")
        self.assertEqual(status, 201)
        status, headers, _ = self.patch(location, 0, data)
        final = self.root / "pq" / "inbox" / "encodes" / "enc.mp4"
        self.assertEqual((status, headers["X-SI-Path"]), (204, str(final)))
        self.assertEqual(self.manager.store.media_meta(str(final))["sha256"], hashlib.sha256(data).hexdigest())
        self.assertNotIn("X-SI-Analysis-Id", headers)                                  # PQ files are not analyzed
        status, _, body = self.create(10, filename="enc.mp4", target="pq-inbox", role="encode")
        self.assertEqual((status, body["error"]), (409, "a file named enc.mp4 already exists in PQ inbox"))
        # Same name appears while the upload runs: the finished upload fails and the existing file is kept.
        status, location, _ = self.create(4, filename="late.mov", target="pq-references")
        self.assertEqual(self.create(4, filename="late.mov", target="pq-references")[0], 409)  # in progress
        (self.root / "pq" / "references" / "late.mov").write_bytes(b"keep")
        status, _, body = self.patch(location, 0, b"new!")
        self.assertEqual((status, body["error"]), (409, "a file named late.mov already exists in PQ references"))
        self.assertEqual((self.root / "pq" / "references" / "late.mov").read_bytes(), b"keep")
        self.assertEqual(self.request("HEAD", location)[0], 410)

    def test_free_space_and_quota(self):
        with mock.patch.object(uploads.shutil, "disk_usage", return_value=Usage(10 << 30, 0, 3 << 30)):
            status, _, body = self.create(2 << 30, filename="big.mov", target="pq-references")
        self.assertEqual(status, 507)
        self.assertIn("not enough free space on PQ references (3.0 GiB free, 4.0 GiB needed)", body["error"])
        (self.root / "pq" / "outputs" / "old.mp4").write_bytes(b"x" * 900)
        status, _, body = self.create(200, filename="e.mp4", target="pq-outputs")
        self.assertEqual(status, 507)
        self.assertIn("upload quota of PQ outputs exceeded", body["error"])
        self.assertEqual(self.create(50, filename="e.mp4", target="pq-outputs")[0], 201)

    def test_terminate_and_expiry(self):
        status, location, _ = self.create(10, filename="a.ts")
        self.assertEqual(self.request("DELETE", location)[0], 204)
        self.assertEqual(self.request("HEAD", location)[0], 410)
        status, location, _ = self.create(10, filename="b.ts")
        upload_id = location.rsplit("/", 1)[1]
        self.assertEqual(self.tus.janitor(time.time() + 2 * 86400)["expired"], 1)
        self.assertFalse(self.tus.part_path(upload_id).exists())
        self.assertEqual(self.request("HEAD", location)[0], 410)


class HelperTests(unittest.TestCase):
    def test_finalize_file_never_overwrites_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            part = root / "x.part"
            part.write_bytes(b"new")
            (root / "dest").mkdir()
            (root / "dest" / "a.mov").write_bytes(b"old")
            with self.assertRaisesRegex(NameClash, "a file named a.mov already exists in Masters"):
                finalize_file(part, root / "dest", "a.mov", label="Masters")
            self.assertEqual(((root / "dest" / "a.mov").read_bytes(), part.read_bytes()), (b"old", b"new"))
            self.assertEqual(finalize_file(part, root / "dest", "b.mov"), (root / "dest" / "b.mov").resolve())
            self.assertFalse(part.exists())
            part.write_bytes(b"newer")
            finalize_file(part, root / "dest", "a.mov", overwrite=True)
            self.assertEqual((root / "dest" / "a.mov").read_bytes(), b"newer")

    def test_safe_name(self):
        self.assertEqual(safe_name("C:\\x\\clip.TS", (".ts",)), "clip.TS")
        for bad in ("", ".x.ts", "a.ts.part", "a\x00.ts", "a.mov"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                safe_name(bad, (".ts",))


if __name__ == "__main__":
    unittest.main()
