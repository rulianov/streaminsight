"""API (gate G10 at unit level): the service handler against the baseline `ApiHandler` + monolith `Notifier` for 24 invalid or odd POSTs and the GET shape
(status, Content-Type, error text, key sets), plus the additive /v1/notifications endpoints and the 503 behaviour."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from notification_service.api import Context, serve_http
from notification_service.notify_vendored import DeliveryError

from .helpers import SLACK, TEAMS, TOKEN, Harness, needs_db, settings

try:
    from streamscope.app import ApiHandler
    from streamscope.notify import Notifier
    from http.server import ThreadingHTTPServer
except ImportError:                                           # pragma: no cover
    Notifier = None


def request(port: int, method: str, path: str, body: Any = None, ctype: str | None = "application/json", raw: bytes | None = None) -> tuple[int, str, Any]:
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Content-Type": ctype} if ctype else {}
    payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
    conn.request(method, path, payload, headers)
    r = conn.getresponse()
    data = r.read()
    try:
        parsed = json.loads(data)
    except ValueError:
        parsed = data
    out = (r.status, r.getheader("Content-Type"), parsed)
    conn.close()
    return out


def shape(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


@needs_db
class ApiTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: []))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.port = self.server.server_port

    def get(self, path):
        return request(self.port, "GET", path)

    def test_health_ready_metrics(self):
        self.assertEqual(self.get("/healthz")[2], {"status": "ok", "problems": []})
        self.assertEqual(self.get("/readyz")[2], {"status": "ready"})
        self.assertEqual(self.get("/nope")[0], 404)
        status, ctype, body = request(self.port, "GET", "/metrics")
        self.assertEqual(status, 200)
        self.assertIn(b"notify_http_requests_total", body)

    def test_v1_status_deliveries_inputs_and_retry(self):
        h = self.h
        h.notifier.save(settings())
        h.fail = [DeliveryError("HTTP 500", retry=True)] * 3
        h.alarm()
        h.tick(1)
        status = self.get("/v1/notifications/status")[2]
        self.assertEqual((status["leader"], status["epoch"], status["outbox"]), ("pod-a", 1, {"queued": 0, "sending": 0, "dead": 1}))
        items = self.get("/v1/notifications/deliveries?state=dead")[2]["items"]
        self.assertEqual((len(items), items[0]["attempts"], items[0]["error"], items[0]["channel"]), (1, 3, "HTTP 500", "NOC"))
        self.assertNotIn("body", items[0])
        self.assertEqual(self.get("/v1/notifications/deliveries?state=bogus")[0], 400)
        self.assertEqual(self.get("/v1/notifications/deliveries?limit=0")[0], 400)
        self.assertEqual(self.get("/v1/notifications/deliveries?channel=zzzzzzzz")[2]["items"], [])
        did = items[0]["id"]
        self.assertEqual(request(self.port, "POST", f"/v1/notifications/deliveries/{did}/retry", {})[0], 202)
        self.assertEqual(request(self.port, "POST", f"/v1/notifications/deliveries/{did}/retry", {})[0], 409)        # already queued
        self.assertEqual(request(self.port, "POST", f"/v1/notifications/deliveries/{did}/retry", {}, ctype="text/plain")[0], 400)
        h.drain_outbox()
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(self.get("/v1/notifications/inputs")[2], {"items": []})
        self.assertEqual(request(self.port, "POST", "/v1/notifications/other", {})[0], 404)

    def test_paging_is_keyset(self):
        h = self.h
        h.notifier.save(settings())
        for i in range(5):
            h.alarm(stream=f"s{i}")
            h.tick(1)
        page1 = self.get("/v1/notifications/deliveries?limit=2")[2]
        page2 = self.get(f"/v1/notifications/deliveries?limit=2&after={page1['next_after']}")[2]
        page3 = self.get(f"/v1/notifications/deliveries?limit=2&after={page2['next_after']}")[2]
        ids = [i["id"] for p in (page1, page2, page3) for i in p["items"]]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(len(set(ids)), 5)
        self.assertIsNone(page3["next_after"])

    def test_database_down_is_503_without_details(self):
        h = self.h
        real = h.store.get_settings
        import psycopg
        h.store.get_settings = lambda: (_ for _ in ()).throw(psycopg.OperationalError("password=hunter2 host=10.1.2.3"))
        status, _, body = self.get("/api/notifications")
        h.store.get_settings = real
        self.assertEqual((status, body), (503, {"error": "database unavailable"}))

    def test_secret_unavailable_is_503_on_save_but_get_still_works(self):
        h = self.h
        h.kube.fail_secret = True
        self.assertEqual(self.get("/api/notifications")[0], 200)
        status, _, body = request(self.port, "POST", "/api/notifications", {"settings": settings()})
        self.assertEqual((status, body), (503, {"error": "webhook secret unavailable"}))

    def test_x_served_by_and_json_only_guard_for_test(self):
        status, ctype, body = request(self.port, "POST", "/api/notifications/test", {"channel": {}}, ctype="text/plain")
        self.assertEqual((status, body), (400, {"error": "send settings as application/json"}))


@needs_db
@unittest.skipUnless(Notifier, "the baseline streamscope (./src) must be importable")
class ParityWithMonolith(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.notifier = Notifier(Path(self.dir.name) / "n.json", list, send=lambda url, payload: "ok", threaded=False)

        class Manager:
            notifier = self.notifier
            settings: dict = {}

        class Handler(ApiHandler):
            manager = Manager()
        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):          # the monolith drops the connection on a non-object body; keep the test output clean
                pass
        self.legacy = Quiet(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.legacy.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.legacy.shutdown(), self.legacy.server_close()))
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: []))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))

    def both(self, method, path, body=None, **kw):
        return (request(self.legacy.server_port, method, path, body, **kw), request(self.server.server_port, method, path, body, **kw))

    def test_get_shape_is_equal_empty_and_configured(self):
        a, b = self.both("GET", "/api/notifications")
        self.assertEqual(shape(a[2]["settings"]), shape(b[2]["settings"]))
        self.assertEqual(set(a[2]) - {"path"}, set(b[2]) - {"path"})
        self.assertEqual(a[1], b[1])
        cfg = {**settings(), "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}, {"id": "bbbbbbbb", "type": "teams", "name": "T", "url": TEAMS},
                                          {"id": "cccccccc", "type": "telegram", "name": "G", "bot_token": TOKEN, "chat_id": "-100", "thread_id": "3"}],
               "rules": [{"id": "dddddddd", "name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1]}], "public_url": "http://10.0.0.1/", "instance_name": " My  box "}
        self.both("POST", "/api/notifications", {"settings": cfg})
        a, b = self.both("GET", "/api/notifications")
        self.assertEqual(a[2]["settings"], b[2]["settings"])                       # same values, same order, same keys (hints included)
        self.assertEqual(list(a[2]["settings"]["channels"][2]), list(b[2]["settings"]["channels"][2]))
        self.assertEqual(shape(a[2]["catalog"]), shape(b[2]["catalog"]))
        self.assertEqual(a[2]["catalog"], b[2]["catalog"])

    def test_invalid_posts_have_the_same_status_and_text(self):
        good = settings()
        cases = [
            {"settings": {"channels": [{"type": "teams", "name": "x", "url": "https://evil.example.com/hook"}]}},
            {"settings": {"channels": [{"type": "slack", "name": "x", "url": "http://hooks.slack.com/services/a"}]}},
            {"settings": {"channels": [{"type": "slack", "name": "x", "url": "https://hooks.slack.com/other/a"}]}},
            {"settings": {"channels": [{"type": "telegram", "name": "x", "bot_token": "nope", "chat_id": "1"}]}},
            {"settings": {"channels": [{"type": "telegram", "name": "x", "bot_token": TOKEN, "chat_id": "abc"}]}},
            {"settings": {"channels": [{"type": "telegram", "name": "x", "bot_token": TOKEN, "chat_id": "1", "thread_id": "zz"}]}},
            {"settings": {"channels": [{"type": "fax", "name": "x"}]}},
            {"settings": {"channels": [{"type": "slack", "name": "  ", "url": SLACK}]}},
            {"settings": {"channels": ["nope"]}},
            {"settings": {"channels": "nope"}},
            {"settings": {"channels": [{"type": "slack", "name": "n", "url": SLACK}] * 21}},
            {"settings": {**good, "input_down_after_s": "abc"}},
            {"settings": {**good, "input_down_after_s": 1}},
            {"settings": {**good, "group_window_s": 999}},
            {"settings": {**good, "max_per_minute": 0}},
            {"settings": {**good, "heartbeat_interval_s": 5}},
            {"settings": {**good, "public_url": "ftp://x"}},
            {"settings": {**good, "heartbeat_url": "nope"}},
            {"settings": {**good, "rules": [{"name": "r", "channels": ["aaaaaaaa"], "alarms": True}]}},
            {"settings": {**good, "rules": [{"name": "r", "channels": ["zzzzzzzz"], "priorities": [1]}]}},
            {"settings": {**good, "rules": [{"name": "r", "channels": ["aaaaaaaa"], "priorities": [1], "alarms": False, "input_state": False}]}},
            {"settings": {**good, "rules": [{"name": "r", "channels": ["aaaaaaaa"], "priorities": [1], "health_min_severity": "loud"}]}},
            {"settings": {**good, "rules": [{"name": "r", "channels": ["aaaaaaaa"], "priorities": [1], "inputs": ["bad id"]}]}},
            {"settings": {**good, "rules": [{"name": "r", "channels": ["aaaaaaaa"], "codes": ["bad code!"]}]}},
        ]
        self.assertGreaterEqual(len(cases), 20)
        for n, case in enumerate(cases):
            with self.subTest(n):
                a, b = self.both("POST", "/api/notifications", case)
                self.assertEqual((a[0], a[2]), (b[0], b[2]))
                self.assertEqual(a[0], 400)

    def test_json_only_and_malformed_bodies(self):
        for kw in ({"ctype": "text/plain", "body": {"settings": settings()}}, {"ctype": "application/x-www-form-urlencoded", "body": {}},
                   {"ctype": "application/json", "raw": b"{not json"}, {"ctype": None, "body": {"settings": settings()}}):
            with self.subTest(kw):
                a, b = self.both("POST", "/api/notifications", kw.pop("body", None), **kw)
                self.assertEqual((a[0], a[2]), (b[0], b[2]))
        # a JSON body that is not an object: the monolith drops the connection (AttributeError), the service answers 400 (deliberate deviation)
        for raw in (b"[]", b'"str"'):
            self.assertEqual(request(self.server.server_port, "POST", "/api/notifications", raw=raw)[:1], (400,))
            with self.assertRaises(Exception):
                request(self.legacy.server_port, "POST", "/api/notifications", raw=raw)
        a, b = self.both("POST", "/api/notifications/test", {"channel": {"type": "slack", "name": "x", "url": "http://hooks.slack.com/services/a"}})
        self.assertEqual((a[0], a[2]), (b[0], b[2]))
        a, b = self.both("POST", "/api/notifications/test", {"channel": {"type": "fax"}})
        self.assertEqual((a[0], a[2]), (b[0], b[2]))

    def test_revision_conflict_text(self):
        a, b = self.both("POST", "/api/notifications", {"settings": settings(), "revision": "stale"})
        self.assertEqual((a[0], a[2]), (b[0], b[2]))
        self.assertEqual(b[2], {"error": "notification settings were changed elsewhere; reload the page"})


if __name__ == "__main__":
    unittest.main()
