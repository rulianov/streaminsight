"""Cycle 21 inbox fix in the cluster: the real InboxWatcher with the PqRelocator hook (pq-service faked at the HTTP-call level
and once over real HTTP). Same outcomes as the monolith tests in tests/test_upload_servers.py (pick-up, running comparison
defers the move, manual move), with the pq-service contract POST /v1/relocate/check and POST /v1/relocate."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from streamscope.inbox import InboxWatcher

from media_ingest.__main__ import Roots
from media_ingest.relocate import UNAVAILABLE, PqRelocator


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class MetaStore:
    """What InboxWatcher needs from media-catalog (CatalogStore over HTTP in production)."""

    def __init__(self):
        self.rows = {}

    def media_meta(self, path):
        return self.rows.get(path)

    def update_media_meta(self, path, fields):
        self.rows.setdefault(path, {}).update(fields)
        return self.rows[path]

    def delete_capture_meta(self, path):
        self.rows.pop(path, None)

    def event(self, *a, **k):
        pass


class FakePq:
    """pq-service's two endpoints over an in-memory job list."""

    def __init__(self):
        self.running = {}            # path -> job id
        self.calls = []
        self.down = False
        self.rewrite_fails = 0

    def __call__(self, path, body):
        self.calls.append((path, body))
        if self.down:
            raise urllib.error.URLError("connection refused")
        if path == "/v1/relocate/check":
            ids = [self.running[body["path"]]] if body["path"] in self.running else []
            return {"running": ids, "reason": f"used by the running picture-quality comparison {', '.join(ids)}" if ids else ""}
        if self.rewrite_fails:
            self.rewrite_fails -= 1
            raise OSError("pq-service restarting")
        return {"old": body["old"], "new": body["new"], "jobs": ["1700000000-aaaaaaaa"]}


class RelocateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.pq_dir = self.root / "pq"
        for folder in ("references", "outputs", "inbox/references", "inbox/encodes", "inbox/other"):
            (self.pq_dir / folder).mkdir(parents=True)
        self.inbox = self.pq_dir / "inbox"
        self.clock = Clock()
        self.store = MetaStore()
        self.pq = FakePq()
        self.relocator = PqRelocator("http://pq", call=self.pq)
        self.settings = {"quota_bytes": 1 << 40, "quiet_s": 60, "auto_move": True}
        self.watcher = InboxWatcher(self.inbox, Roots(self.pq_dir), self.store, None, settings=lambda: self.settings,
                                    clock=self.clock, relocate=self.relocator, moved_file=self.root / "inbox-moved.json")

    def tearDown(self):
        for folder, _, _ in os.walk(self.inbox):
            os.chmod(folder, 0o775)
        self.tmp.cleanup()

    def write(self, rel, age=120.0):
        path = self.inbox / rel
        path.write_bytes(b"x" * 100)
        os.utime(path, (self.clock.now - age, self.clock.now - age))
        return path.resolve()

    def settle(self):
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()

    def state(self, name):
        return next(f for f in self.watcher.list()["files"] if f["name"] == name)

    def test_pick_up_asks_pq_service_then_rewrites(self):
        old = self.write("references/master.mov")
        self.settle()
        new = (self.pq_dir / "references" / "master.mov").resolve()
        self.assertTrue(new.is_file())
        self.assertEqual(self.state("master.mov")["state"], "moved")
        self.assertEqual(self.pq.calls, [("/v1/relocate/check", {"path": str(old)}),
                                         ("/v1/relocate", {"old": str(old), "new": str(new)})])
        self.assertEqual(self.watcher.moved_path(str(old)), new)

    def test_running_comparison_defers_the_move(self):
        old = self.write("encodes/e.mp4")
        self.pq.running[str(old)] = "1700000003-dddddddd"
        self.settle()
        self.assertTrue(old.is_file())
        record = self.state("e.mp4")
        self.assertEqual(record["state"], "in-use")
        self.assertIn("1700000003-dddddddd", record["error"])
        with self.assertRaisesRegex(ValueError, "running picture-quality comparison"):
            self.watcher.move({"path": str(old), "target": "pq-outputs"})
        self.assertNotIn("/v1/relocate", [c[0] for c in self.pq.calls])
        del self.pq.running[str(old)]
        self.clock.now += 30
        self.watcher.scan()
        new = (self.pq_dir / "outputs" / "e.mp4").resolve()
        self.assertTrue(new.is_file())
        self.assertEqual(self.state("e.mp4")["state"], "moved")
        self.assertEqual(self.pq.calls[-1], ("/v1/relocate", {"old": str(old), "new": str(new)}))
        self.assertEqual(self.store.rows[str(new)]["role"], "encode")           # metadata carried over
        self.assertNotIn(str(old), self.store.rows)

    def test_unreachable_pq_service_keeps_the_file(self):
        old = self.write("references/r.mov")
        self.pq.down = True
        self.settle()
        self.assertTrue(old.is_file())
        self.assertEqual((self.state("r.mov")["state"], self.state("r.mov")["error"]), ("in-use", UNAVAILABLE))
        self.pq.down = False
        self.clock.now += 30
        self.watcher.scan()
        self.assertTrue((self.pq_dir / "references" / "r.mov").is_file())

    def test_failed_rewrite_is_retried(self):
        old = self.write("other/o.mov")
        self.settle()
        self.pq.rewrite_fails = 2
        result = self.watcher.move({"path": str(old), "target": "pq-references", "name": "o-master.mov"})
        self.assertTrue(Path(result["path"]).is_file())                       # the move itself went ahead
        self.assertEqual(len(self.relocator.pending), 1)
        self.assertEqual(self.relocator.retry_pending(), 1)                   # still failing
        self.assertEqual(self.relocator.retry_pending(), 0)
        self.assertEqual(self.pq.calls[-1], ("/v1/relocate", {"old": str(old), "new": result["path"]}))

    def test_without_a_pq_url_it_moves_as_before(self):
        self.watcher.relocate = PqRelocator("")
        self.write("references/plain.mov")
        self.settle()
        self.assertTrue((self.pq_dir / "references" / "plain.mov").is_file())


class HttpTests(unittest.TestCase):
    def test_real_http_calls(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, body))
                answer = {"running": ["1700000000-aaaaaaaa"], "reason": "busy"} if self.path.endswith("check") else {"jobs": []}
                raw = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            relocator = PqRelocator(f"http://127.0.0.1:{httpd.server_address[1]}/")
            from streamscope.pq_jobs import FileInUse
            with self.assertRaisesRegex(FileInUse, "busy"):
                relocator(Path("/x/a.mov"), lambda: Path("/y/a.mov"))
            self.assertEqual(seen, [("/v1/relocate/check", {"path": "/x/a.mov"})])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
