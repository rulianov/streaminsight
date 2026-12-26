import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from streamscope import app, channel_settings as cs, incident_api, incident_messages, scte35_watch
from streamscope.store import Store

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "channel_links_markers.json").read_text())


class DocumentTest(unittest.TestCase):
    def test_refusals(self):
        link = {"stream_id": "b", "relation": "backup"}
        for links in ({"items": [link, link]}, {"items": [{**link, "relation": "x"}]}, {"items": [link] * 9}, {"x": 1}, {"v": 2, "items": []}):
            with self.subTest(links=links), self.assertRaises(ValueError):
                cs.merge(cs.empty(), {"links": links})
        for markers in ({"no_marker_h": 0}, {"no_return_s": True}, {"overrun_s": 3601}, {"x": 1}, []):
            with self.subTest(markers=markers), self.assertRaises(ValueError):
                cs.merge(cs.empty(), {"markers": markers})

    def test_off_is_off(self):
        doc = cs.merge(cs.empty(), {"links": {"items": []}, "markers": {"no_marker_h": None}})
        self.assertEqual(doc, cs.empty())
        self.assertIsNone(cs.markers_of(doc))
        self.assertEqual(cs.links_of({**doc, "links": {"x": 1}}), [])      # stored by an earlier release: ignored

    def test_views_leave_out_channels_that_are_gone(self):
        doc = cs.merge(cs.empty(), {"links": {"items": [{"stream_id": "gone", "relation": "backup"}]}})
        self.assertEqual(cs.links_view({"a": doc})["links"], [])


class RouteTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = Store(Path(folder.name) / "s.db")
        manager = SimpleNamespace(store=store, settings={"access_log": False, "streams": [{"id": "ch-1"}, {"id": "ch-2"}]})
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def check(self, name):
        want = FIXTURE[name]
        request = want["request"]
        body = json.dumps(request["body"]).encode() if "body" in request else None
        headers = {"Content-Type": request["content_type"]} if body else {}
        req = urllib.request.Request(self.base + request["path"], body, headers, method=request["method"])
        with urllib.request.urlopen(req) as answer:
            self.assertEqual((answer.status, json.loads(answer.read())), (want["status"], want["response"]), name)

    def test_fixture(self):
        for name in ("put", "links", "markers", "off"):
            self.check(name)

    def test_empty_route_modules_take_nothing(self):
        for module in (incident_api, incident_messages, scte35_watch):
            self.assertFalse(module.handle(None, "GET", "/api/status", {}))
        self.assertIsNone(scte35_watch.start(None))
