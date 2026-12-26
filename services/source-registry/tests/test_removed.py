"""metrics-service is told about a deleted input; a failure does not fail the deletion."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from source_registry import removed


class Tell(unittest.TestCase):
    def test_the_id_is_sent_and_errors_are_swallowed(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        removed.tell(url, "a")
        server.shutdown()
        server.server_close()
        removed.tell(url, "a")            # nobody listens
        removed.tell("", "a")             # not configured
        self.assertEqual(seen, [("/v1/admin/removed", {"source_id": "a"})])


if __name__ == "__main__":
    unittest.main()
