"""Cycle 16a: legacyUrl="" is the legacy-free mode. No request is ever proxied to an empty URL; history comes from historyUrl."""
from __future__ import annotations

import json
import unittest

from probe_gateway.config import Config

from .legacy_harness import call
from .rigs import FakeBus, GatewayRig, Stub, json_reply

UNKNOWN = {"error": "unknown input"}
NOT_FOUND = {"error": "not found"}


class LegacyFreeTests(unittest.TestCase):
    def setUp(self):
        self.history = Stub(body=b'{"who":"history"}')
        self.registry = Stub(status=201, body=b'{"who":"registry"}')
        self.bus = FakeBus(lambda *a: json_reply({"ok": 1}))
        self.rig = GatewayRig([], bus=self.bus, with_legacy=False, legacy_url="", history_url=self.history.url)

    def tearDown(self):
        self.rig.close()
        self.history.close()
        self.registry.close()

    def _call(self, method, path, body=None):
        status, _headers, raw = call(self.rig.port, method, path, body)
        return status, json.loads(raw)

    def test_mode_has_no_legacy_upstream(self):
        self.assertIsNone(self.rig.ctx.legacy)
        self.assertEqual(Config.from_env({"PG_LEGACY_URL": ""}).legacy_url, "")
        self.assertEqual(Config.from_env({"PG_LEGACY_URL": ""}).history, "")
        self.assertTrue(Config.from_env({}).legacy_url)                      # unset still means the default

    def test_missing_cr_is_400_unknown_input(self):
        for path in ("/api/streams/nope/thumbnail", "/api/streams/nope/pidstats?seconds=30"):
            self.assertEqual(self._call("GET", path), (400, UNKNOWN), path)
        for path in ("/api/capture", "/api/capture/stop", "/api/capture/trigger"):
            self.assertEqual(self._call("POST", path, {"stream_id": "nope"}), (400, UNKNOWN), path)
        self.assertEqual(self._call("DELETE", "/api/capture/trigger", {"stream_id": "nope"}), (400, UNKNOWN))
        self.assertEqual(self.bus.requests, [])

    def test_engine_legacy_cr_is_also_unknown(self):
        self.rig.probe_source("old", engine="legacy")
        self.assertEqual(self._call("GET", "/api/streams/old/thumbnail"), (400, UNKNOWN))

    def test_unknown_paths_are_404(self):
        for method, path in (("GET", "/api/other"), ("GET", "/api/streams/x/unknown"), ("HEAD", "/nope"), ("OPTIONS", "/api/streams"),
                             ("PUT", "/api/streams/x"), ("DELETE", "/api/streams/x"), ("POST", "/api/streams")):
            status, _h, raw = call(self.rig.port, method, path, {"a": 1} if method in ("POST", "PUT", "DELETE") else None)
            self.assertEqual(status, 404, (method, path))
            if method != "HEAD":
                self.assertEqual(json.loads(raw), NOT_FOUND, (method, path))

    def test_history_comes_from_history_url(self):
        for suffix in ("bitrates", "srt", "series"):
            status, headers, raw = call(self.rig.port, "GET", f"/api/streams/x/{suffix}?since=1")
            self.assertEqual((status, json.loads(raw), headers["X-Si-Upstream"]), (200, {"who": "history"}, "history"), suffix)
        self.assertEqual(self.history.seen[0][1], "/api/streams/x/bitrates?since=1")

    def test_probe_sources_still_work(self):
        self.rig.probe_source("x", engine="probe")
        status, _ = self._call("GET", "/api/streams/x/pidstats")
        self.assertEqual(status, 200)
        self.assertEqual(len(self.bus.requests), 1)

    def test_no_history_url_and_no_legacy_is_404_not_a_proxy(self):
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url="")
        try:
            status, _h, raw = call(rig.port, "GET", "/api/streams/x/bitrates")
            self.assertEqual((status, json.loads(raw)), (404, NOT_FOUND))
        finally:
            rig.close()

    def test_registry_still_takes_writes(self):
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url="", registry_url=self.registry.url)
        try:
            status, _h, raw = call(rig.port, "POST", "/api/streams", {"id": "n"})
            self.assertEqual((status, json.loads(raw)), (201, {"who": "registry"}))
            self.assertEqual(call(rig.port, "GET", "/api/other")[0], 404)
        finally:
            rig.close()


class NonEmptyLegacyRegressionTests(unittest.TestCase):
    """With a legacyUrl the behaviour is unchanged: unknown CR and unknown paths go to legacy-core, history falls back to it."""

    def test_proxy_behaviour_unchanged(self):
        legacy = Stub(body=b'{"who":"legacy"}')
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url=legacy.url)
        try:
            for method, path, body in (("GET", "/api/streams/nope/thumbnail", None), ("GET", "/api/streams/nope/pidstats", None),
                                       ("GET", "/api/other", None), ("GET", "/api/streams/x/bitrates", None),
                                       ("POST", "/api/capture", {"stream_id": "nope"}), ("POST", "/api/streams", {"id": "n"}),
                                       ("DELETE", "/api/capture/trigger", {"stream_id": "nope"})):
                status, headers, raw = call(rig.port, method, path, body)
                self.assertEqual((status, json.loads(raw), headers["X-Si-Upstream"]), (200, {"who": "legacy"}, "history" if "bitrates" in path else "legacy-core"), path)
            self.assertEqual(len(legacy.seen), 7)
        finally:
            rig.close()
            legacy.close()


if __name__ == "__main__":
    unittest.main()
