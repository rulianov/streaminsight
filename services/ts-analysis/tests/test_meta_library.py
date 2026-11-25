"""Cycle 29: the analysis of a PQ reference/output shows the title and description saved under Picture quality (the details live in the
library, /api/files does not list the pq/ roots)."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from ts_analysis.adapters import MetaCache

FILES = {"files": [{"path": "/c/cap.ts", "meta": {"title": "Capture"}}]}
LIBRARY = {"roots": [], "files": [
    {"path": "/c/cap.ts", "meta": {"title": "Library says other"}},
    {"path": "/pq/references/a.ts", "meta": {"title": "Studio Title source v3", "description": "ref", "role": "reference", "tags": []}},
    {"path": "/pq/outputs/b.ts", "meta": {}}]}


def serve(routes):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = routes.get(self.path)
            if body is None:
                self.send_response(404); self.end_headers(); return
            raw = json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class LibraryMetaTests(unittest.TestCase):
    def test_pq_file_details_come_from_the_library_and_captures_keep_theirs(self):
        srv = serve({"/api/files": FILES, "/api/library?kind=all": LIBRARY})
        self.addCleanup(srv.shutdown)
        meta = MetaCache(f"http://127.0.0.1:{srv.server_port}/api/files")
        self.assertEqual(meta.lookup("/pq/references/a.ts")["title"], "Studio Title source v3")
        self.assertEqual(meta.lookup("/c/cap.ts"), {"title": "Capture"})  # /api/files wins, byte-identical to before
        self.assertIsNone(meta.lookup("/pq/outputs/b.ts"))               # no details saved: capture stays null

    def test_old_catalog_without_library_behaves_as_before(self):
        srv = serve({"/api/files": FILES})
        self.addCleanup(srv.shutdown)
        meta = MetaCache(f"http://127.0.0.1:{srv.server_port}/api/files")
        self.assertEqual(meta.lookup("/c/cap.ts"), {"title": "Capture"})
        self.assertIsNone(meta.lookup("/pq/references/a.ts"))

    def test_library_url_only_for_the_gateway_files_url(self):
        self.assertEqual(MetaCache("http://h/api/files").library_url(), "http://h/api/library?kind=all")
        self.assertEqual(MetaCache("http://h/other").library_url(), "")
        self.assertEqual(MetaCache("").library_url(), "")


if __name__ == "__main__":
    unittest.main()
