"""POST/GET /api/inputs/test (2.3.0): the single application's checks and answers, the work passed to source-controller."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .legacy_harness import call
from .rigs import GatewayRig


class Controller:
    def __init__(self) -> None:
        outer = self
        self.requests: list[tuple[str, str, Any]] = []
        self.answer: tuple[int, bytes] = (202, b'{"id":"0123abcd"}')

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _go(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                outer.requests.append((self.command, self.path, json.loads(raw) if raw else None))
                self.send_response(outer.answer[0])
                self.send_header("Content-Length", str(len(outer.answer[1])))
                self.end_headers()
                self.wfile.write(outer.answer[1])

            do_GET = do_POST = _go

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class InputTestRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = Controller()
        self.addCleanup(self.controller.close)
        self.rig = GatewayRig(source_controller_url=self.controller.url)
        self.addCleanup(self.rig.close)

    def ask(self, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        status, _, data = call(self.rig.port, method, path, body, headers)[:3]
        return status, json.loads(data)

    def test_start_and_read(self) -> None:
        self.assertEqual(self.ask("POST", "/api/inputs/test", {"url": "srt://192.0.2.1:9000?mode=listener"}),
                         (202, {"id": "0123abcd"}))
        method, path, sent = self.controller.requests[0]
        self.assertEqual((method, path), ("POST", "/v1/input-tests"))
        self.assertEqual((sent["url"], sent["link_mode"]), ("srt://192.0.2.1:9000", "listener"))
        self.controller.answer = (200, b'{"state":"running"}')
        self.assertEqual(self.ask("GET", "/api/inputs/test/0123abcd"), (200, {"state": "running"}))
        self.assertEqual(self.controller.requests[1][:2], ("GET", "/v1/input-tests/0123abcd"))

    def test_refused_here(self) -> None:
        status, body = self.ask("POST", "/api/inputs/test", {"url": "http://192.0.2.1/"})
        self.assertEqual((status, body), (400, {"error": "url must be udp, rtp, srt or rist"}))
        self.assertEqual(self.ask("GET", "/api/inputs/test/..%2F..%2Fmetrics")[0], 404)
        self.assertEqual(self.controller.requests, [])

    def test_answers_of_the_controller(self) -> None:
        for answer in ((429, b'{"error":"busy"}'), (404, b'{"error":"unknown test"}')):
            self.controller.answer = answer
            self.assertEqual(self.ask("GET", "/api/inputs/test/0123abcd"), (answer[0], json.loads(answer[1])))
        for answer in ((500, b"<html>"), (200, b"[1]")):
            self.controller.answer = answer
            self.assertEqual(self.ask("GET", "/api/inputs/test/0123abcd")[0], 503)

    def test_controller_away(self) -> None:
        self.rig.ctx.tests.base = "http://127.0.0.1:9"
        self.assertEqual(self.ask("POST", "/api/inputs/test", {"url": "udp://192.0.2.1:5000"}),
                         (503, {"error": "input tests are unavailable; try again"}))


if __name__ == "__main__":
    unittest.main()
