"""Channel settings (2.3.0 package 30): the document, the Docker store and the routes of the single application."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import api_ext, app, channel_settings as cs
from streamscope.store import Store

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class DocumentTest(unittest.TestCase):
    def test_empty_document_is_the_contract(self) -> None:
        self.assertEqual(cs.empty(), json.loads((FIXTURES / "channel_settings.json").read_text())["get"]["settings"])

    def test_merge_keeps_what_is_not_sent_and_replaces_contacts(self) -> None:
        stored = cs.merge(cs.empty(), {"contacts": {"encoder": " one ", "network": "two"},
                                     "links": {"items": [{"stream_id": "b", "relation": "backup"}]}})
        self.assertEqual(stored["contacts"]["encoder"], "one")
        after = cs.merge(stored, {"contacts": {"network": "three"}})
        self.assertEqual(after["contacts"], {"sender": "", "network": "three", "encoder": "", "admin": ""})
        self.assertEqual(after["links"], stored["links"])

    def test_refusals_do_not_repeat_the_value(self) -> None:
        secret = "Private Person 555-0100"
        for change in (None, [], {"other": secret}, {"contacts": {"boss": secret}}, {"contacts": {"encoder": secret * 20}},
                       {"contacts": {"encoder": secret + "\n"}}, {"contacts": secret}, {"profile": secret}, {"v": 2}):
            with self.subTest(change=str(change)[:40]), self.assertRaises(ValueError) as caught:
                cs.merge(cs.empty(), change)
            self.assertNotIn("Private", str(caught.exception))

    def test_size_limit_and_round_trip(self) -> None:
        with self.assertRaises(ValueError):
            cs.encode(1, {**cs.empty(), "links": {"x": "y" * cs.MAX_BYTES}})
        doc = cs.merge(cs.empty(), {"contacts": {"encoder": "Zoë"}})
        self.assertEqual(cs.decode(cs.encode(3, doc)), (3, doc))
        for broken in (None, "", "{", "[1]", '{"revision":"1"}', '{"revision":1}'):
            self.assertEqual(cs.decode(broken), (0, cs.empty()))


class RouteTest(unittest.TestCase):
    """The handler the server runs (app.ExtApiHandler) over a real SQLite store and a minimal manager."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "a.db")
        streams = [{"id": "a"}, {"id": "b c"}]

        def delete_stream(channel: str) -> bool:
            before = len(streams)
            streams[:] = [s for s in streams if s["id"] != channel]
            return len(streams) != before

        manager = SimpleNamespace(store=self.store, settings={"streams": streams}, delete_stream=delete_stream)
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.db.close()
        self.tmp.cleanup()

    def call(self, method: str, path: str, body=None, content_type="application/json"):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": content_type} if data is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_get_put_conflict_as_in_the_fixture(self) -> None:
        fixture = json.loads((FIXTURES / "channel_settings.json").read_text())
        path = fixture["path"]
        self.assertEqual(self.call("GET", path), (200, fixture["get"]))
        self.assertEqual(self.call("PUT", path, fixture["put_request"]), (200, fixture["put_response"]))
        self.assertEqual(self.call("PUT", path, fixture["put_request"]), (409, fixture["conflict_409"]))
        self.assertEqual(self.call("GET", path), (200, fixture["put_response"]))

    def test_errors(self) -> None:
        path = "/api/channel-settings/a"
        self.assertEqual(self.call("GET", "/api/channel-settings/zz")[0], 404)
        self.assertEqual(self.call("PUT", "/api/channel-settings/zz", {"revision": 0, "settings": {}})[0], 404)
        for body in ({"settings": {}}, {"revision": True, "settings": {}}, {"revision": 0}, [], b"{"):
            self.assertEqual(self.call("PUT", path, body)[0], 400, body)
        self.assertEqual(self.call("PUT", path, {"revision": 0, "settings": {}}, "text/plain")[0], 400)
        self.assertEqual(self.call("DELETE", path)[0], 404)
        self.assertEqual(self.call("GET", "/api/channel-settings/b%20c")[1]["id"], "b c")

    def test_deleting_the_channel_drops_its_settings(self) -> None:
        for channel in ("a", "b%20c"):
            self.call("PUT", f"/api/channel-settings/{channel}", {"revision": 0, "settings": {}})
        self.assertEqual(self.call("DELETE", "/api/streams/a"), (200, {"deleted": True}))
        self.assertEqual([r[0] for r in self.store.db.execute("SELECT stream_id FROM channel_settings")], ["b c"])

    def test_other_packages_are_registered(self) -> None:
        self.assertEqual([m.__name__.rsplit(".", 1)[-1] for m in api_ext.MODULES],
                         ["expected_content", "channel_settings", "input_test", "mutes", "evidence",
                          "channel_history", "share", "webhooks", "channel_metrics", "profiles",
                          "incident_api", "scte35_watch", "incident_messages",
                          "link_loss", "alarm_search"])
        for module in api_ext.MODULES[1:]:
            self.assertFalse(module.handle(None, "GET", "/api/status", {}))


if __name__ == "__main__":
    unittest.main()
