"""2.3.0: /api/evidence of media-batch-api over fake HTTP services (the shared package code is tested in tests/r2_3/evidence)."""
from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from media_batch import evidence as packages_of
from media_batch.adapters import Service
from media_batch.api import make_handler
from media_batch.config import Config

from .memory_store import MemoryStore

PACKET = b"\x47\x1f\xff\x10" + b"\x00" * 184
NAMES = ("health", "probe", "analysis", "metrics", "alarms", "catalog")


class Upstream(BaseHTTPRequestHandler):
    captures: Path
    seen: list
    fail: set

    def log_message(self, *args: object) -> None:
        pass

    def _answer(self, status: int, data: object, content_type: str = "application/json") -> None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if content_type == "image/jpeg":
            self.send_header("X-Thumbnail-Age", "3.0")
        self.end_headers()
        self.wfile.write(body)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else None
        service, _, path = self.path.lstrip("/").partition("/")
        path = "/" + path.split("?")[0]
        self.seen.append((self.command, service, path, body))
        if service in self.fail:
            self._answer(502, {"error": "not now"})
        elif (service, path) == ("health", "/api/status"):
            self._answer(200, {"streams": [{"id": "a b", "name": "Test", "last_packet_at": time.time(), "capture_seconds": 60,
                                            "channel": {"state": "down", "since": 1.0, "cause": "NO_AUDIO",
                                                        "sentence": "No sound for 52 s"}}]})
        elif (service, self.command, path) == ("probe", "POST", "/api/capture"):
            snapshot = self.captures / "a-buffer.ts"
            snapshot.write_bytes(PACKET * 10)
            self._answer(201, {"path": str(snapshot), "analysis_id": None})
        elif (service, path) == ("probe", "/api/streams/a%20b/thumbnail"):
            self._answer(200, b"\xff\xd8\xff\xd9", "image/jpeg")
        elif (service, path) == ("analysis", "/api/analyze"):
            self._answer(202, {"analysis_id": 7})
        elif (service, path) == ("analysis", "/api/analysis/7"):
            self._answer(200, {"status": "complete", "result": {"path": body or str(self.captures / "a-buffer.ts"), "pids": []}})
        elif (service, path) == ("metrics", "/api/streams/a%20b/series"):
            self._answer(200, {"bucket_s": 1, "rows": [{"t": 1}]})
        elif (service, path) == ("alarms", "/api/alarms/episodes"):
            self._answer(200, {"rows": [{"code": "PID_ERROR", "pid": 257, "start": 1.0, "active": True, "records": 2}]})
        elif (service, self.command, path) == ("catalog", "DELETE", "/api/capture"):
            Path(body["path"]).unlink()
            self._answer(200, {"deleted": True})
        else:
            self._answer(404, {"error": "not found"})

    do_GET = do_POST = do_DELETE = _handle


def serve(handler: type) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server


class ClusterEvidenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        (root / "captures").mkdir()
        self.upstream_handler = type("U", (Upstream,), {"captures": root / "captures", "seen": [], "fail": set()})
        self.upstream = serve(self.upstream_handler)
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        self.cfg = Config.from_env({"MB_DB_URL": "x", "MB_CACHE_DIR": str(root / "cache"),
                                    "MB_MEDIA_ROOTS": json.dumps([str(root / "captures")]),
                                    "MB_EVIDENCE_DIR": str(root / "evidence"),
                                    "MB_EVIDENCE_URLS": json.dumps({name: f"{base}/{name}" for name in NAMES})})
        store = MemoryStore()
        service = Service(self.cfg.media_roots, self.cfg.cache_dir, store)
        self.packages = packages_of.make(self.cfg, service.files)
        self.packages.inline, self.packages.min_free = True, 0
        self.packages.source.poll_s = 0.01
        self.api = serve(make_handler(service, store, self.cfg, None, self.packages))

    def tearDown(self) -> None:
        for server in (self.api, self.upstream):
            server.shutdown()
            server.server_close()
        self.tmp.cleanup()

    def request(self, method: str, path: str, body: object = None) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.api.server_port, timeout=10)
        connection.request(method, path, body=None if body is None else json.dumps(body),
                           headers={"Content-Type": "application/json"} if body is not None else {})
        answer = connection.getresponse()
        data = answer.read()
        connection.close()
        return answer.status, data

    def save(self) -> tuple[dict, zipfile.ZipFile]:
        status, data = self.request("POST", "/api/evidence", {"stream_id": "a b"})
        self.assertEqual(status, 202, data)
        package = json.loads(data)["id"]
        entry = json.loads(self.request("GET", f"/api/evidence/{package}")[1])
        self.assertEqual(entry["state"], "done", entry["error"])
        status, data = self.request("GET", f"/api/evidence/{package}/download")
        self.assertEqual(status, 200)
        archive = zipfile.ZipFile(io.BytesIO(data))
        self.addCleanup(archive.close)
        return entry, archive

    def test_package_over_the_services(self) -> None:
        entry, archive = self.save()
        self.assertEqual(set(archive.namelist()), {"summary.txt", "report.html", "stream.ts", "picture.jpg",
                                                   "timeline.json", "analysis.json"})
        self.assertEqual(archive.read("stream.ts"), PACKET * 10)
        self.assertIn("No sound for 52 s", archive.read("summary.txt").decode())
        self.assertNotIn(self.tmp.name, archive.read("analysis.json").decode())
        capture = next(c for c in self.upstream_handler.seen if c[:3] == ("POST", "probe", "/api/capture"))
        self.assertEqual(capture[3], {"stream_id": "a b", "analyze": False})
        self.assertEqual(list(self.upstream_handler.captures.iterdir()), [])      # the temporary snapshot is deleted
        self.assertEqual(self.request("DELETE", f"/api/evidence/{entry['id']}")[0], 200)
        self.assertEqual(json.loads(self.request("GET", "/api/evidence")[1]), {"v": 1, "packages": []})

    def test_services_that_are_away_are_named(self) -> None:
        self.upstream_handler.fail = {"probe", "analysis", "alarms", "metrics"}
        _, archive = self.save()
        summary = archive.read("summary.txt").decode()
        for text in ("Stream file: probe: not now", "Picture: probe: not now", "Timeline: metrics", "Alarm history: alarms"):
            self.assertIn(text, summary)
        self.upstream_handler.fail = {"health"}
        status, data = self.request("POST", "/api/evidence", {"stream_id": "a b"})
        self.assertEqual((status, json.loads(data)), (400, {"error": "health: not now"}))

    def test_settings_and_automatic(self) -> None:
        self.assertEqual(self.request("PUT", "/api/evidence/settings", {"automatic": True})[0], 200)
        self.assertEqual(len(self.packages.auto_once()), 1)
        self.assertEqual(self.packages.auto_once(), [])

    def test_switched_off(self) -> None:
        self.assertIsNone(packages_of.make(Config.from_env({"MB_DB_URL": "x"}), None))
        self.assertEqual(self.request("DELETE", "/api/other")[0], 404)


if __name__ == "__main__":
    unittest.main()
