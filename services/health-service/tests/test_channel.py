"""`channel` (2.2.0) and `service` in /api/status and /v1/status, through the real handler. No PostgreSQL: status does not read it."""
from __future__ import annotations

import contextlib
import json
import threading
import unittest
from http.client import HTTPConnection
from types import SimpleNamespace

from health_service.api import Context, serve_http
from health_service.config import Config
from health_service.kubecache import KubeCache
from health_service.metrics import Metrics
from health_service.nodes import NodeCache
from health_service.selection import SourceFeed
from health_service.tz import TimezoneProvider

from .fakes import cr

NOW = 1_798_000_000.0


def service(**kw):
    return {"v": 1, "state": "up", "since": NOW - 60, "flags": 0, "severe_s": 0, "good_s": 60, "errored_60s": 0, "partial_since": None,
            "samples": 60, "at": NOW, "severe_at": None, "severe_since": None, "severe_flags": 0, "errored_since": None,
            "tracks": {"video": [0, 1], "audio": [0, 2]}, "added_later": [1], **kw}


def no_sound():
    return service(state="down", since=NOW - 52, flags=64, severe_s=52, good_s=0, severe_at=NOW, severe_since=NOW - 52, severe_flags=64,
                   tracks={"video": [0, 1], "audio": [2, 2]})


def probe(published=NOW, **kw):
    return {"engine_hint": "probe", "active": True, "shadow": False, "published_at": published, "status": "running", "name": "Ch",
            "enabled": True, "last_packet_at": published, "active_alarms": [], "metrics": {"pid_packets": {"256": 4}}, **kw}


def legacy(polled=NOW, **kw):
    return {"engine_hint": "legacy", "polled_at": polled, "status": "running", "name": "Ch", "enabled": True, "last_packet_at": polled,
            "active_alarms": [], **kw}


class Channel(unittest.TestCase):
    def setUp(self):
        clock = lambda: NOW                                                                                   # noqa: E731
        self.feed, kcache = SourceFeed(clock=clock), KubeCache(clock=clock)
        self.feed.on_bridge({"ok": True, "polled_at": NOW})
        new = {"record": "probe", "engine": "probe"}
        kcache.set_crs([cr("down", "down", position=1, **new), cr("old", "old", position=2, **new), cr("gone", "gone", position=3, **new),
                        cr("off", "off", position=4, enabled=False), cr("leg", "leg", position=5), cr("frozen", "frozen", position=6),
                        cr("noage", "noage", position=7)])
        self.feed.on_state("down", probe(service=no_sound()))
        self.feed.on_state("old", probe())                                                                     # a probe-worker before 2.2.0
        self.feed.on_state("gone", probe(published=NOW - 30, service=service()))
        self.feed.on_state("leg", legacy(polled=NOW - 2, snapshot_age_s=0.5, service=service(), channel={"state": "down"}))
        self.feed.on_state("frozen", legacy(polled=NOW - 30, service=service()))
        entry = legacy(service=service())
        del entry["polled_at"]
        self.feed.on_state("noage", entry)
        cfg = Config.from_env({"HS_DB_URL": "postgresql://127.0.0.1/unused", "POD_NAME": "p", "POD_NAMESPACE": "ns", "HS_NATS_URL": "",
                               "HS_DISKS": "[]"})
        store = SimpleNamespace(api_scope=contextlib.nullcontext)
        ctx = Context(cfg, store, None, Metrics(), NodeCache(clock=clock), self.feed, kcache, None, None,
                      TimezoneProvider("", "America/New_York", clock=clock), None, None, lambda: 0, clock, ready=lambda: [])
        self.ctx = ctx
        self.httpd = serve_http(0, ctx)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def get(self, path):
        conn = HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            return json.loads(response.read())
        finally:
            conn.close()

    def check(self, items):
        got = {i["id"]: (i["channel"]["state"], i["channel"]["basis"]) for i in items}
        self.assertEqual(got, {"down": ("down", "flags"), "old": ("ok", "fallback"), "gone": ("not_monitored", "fallback"),
                               "off": ("not_monitored", "fallback"), "leg": ("ok", "flags"), "frozen": ("not_monitored", "flags"),
                               "noage": ("not_monitored", "flags")})
        by = {i["id"]: i for i in items}
        self.assertEqual(by["down"]["channel"]["sentence"], "No sound for 52 s")
        self.assertEqual(by["down"]["service"], no_sound())                                                   # extra keys included
        self.assertNotIn("service", by["old"])

    def test_api_status_full_and_lite(self):
        for path in ("/api/status", "/api/status?lite=1"):
            with self.subTest(path):
                self.check(self.get(path)["streams"])

    def test_v1_status(self):
        self.check(self.get("/v1/status")["items"])

    def test_a_maintenance_window_labels_the_channel(self):                                                    # 2.3.0
        planned = {"name": "Head-end work", "until": NOW + 3600}
        self.ctx.planned = lambda sid, now: planned if sid == "down" else None
        for path, key in (("/api/status", "streams"), ("/v1/status", "items")):
            by = {i["id"]: i["channel"] for i in self.get(path)[key]}
            self.assertEqual((by["down"]["state"], by["down"]["planned"]), ("down", planned))
            self.assertNotIn("planned", by["old"])

    def test_content_checks_reach_the_channel(self):                                                           # 2.4.0
        content = {"v": 1, "state": "fault", "black_since": NOW - 30, "frozen_since": None, "silent_since": None, "reason": ""}
        info = {"programs": [{"number": 1, "video": [], "audio": [], "captions": False, "scte35": False}]}
        self.feed.on_state("down", probe(service=service(), content=content, service_info=info))
        for path, key in (("/api/status", "streams"), ("/v1/status", "items")):
            by = {i["id"]: i for i in self.get(path)[key]}
            self.assertEqual((by["down"]["channel"]["state"], by["down"]["channel"]["code"], by["down"]["channel"]["content"]["state"]),
                             ("degraded", "BLACK_PICTURE", "fault"))
            self.assertNotIn("content", by["old"]["channel"])
        full = {i["id"]: i for i in self.get("/api/status")["streams"]}["down"]
        self.assertEqual((full["content"], full["service_info"]), (content, info))


if __name__ == "__main__":
    unittest.main()
