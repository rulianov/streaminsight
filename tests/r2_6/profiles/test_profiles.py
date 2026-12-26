"""Channel profiles and "learn normal" (2.6.0 package 6C): the pure functions and the routes of the single application."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import app, channel_settings as cs, profiles, service_state as ss
from streamscope.monitor import MonitorManager, StreamConfig

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "profiles.json").read_text())
SINCE = 1_000_000.0


def rows(seconds: int, first: float = SINCE + 1, bitrate: float = 8e6, df: float | None = 20.0, jitter: float | None = 5.0,
         pcr: float = 30.0, flags: int | None = 0) -> list[tuple]:
    return [(first + i, bitrate, df, jitter, pcr, flags) for i in range(seconds)]


def propose(data: list[tuple]) -> dict:
    return profiles.propose("a", data, 24, SINCE, SINCE + 86400)


class ProfileTest(unittest.TestCase):
    def test_every_profile_is_a_valid_input_setting(self) -> None:
        self.assertEqual(len(profiles.PROFILES), 4)
        for profile in profiles.PROFILES:
            self.assertEqual(profiles.clean_values(profile["values"]), profile["values"])
            StreamConfig(id="a", name="A", url="udp://192.0.2.1:1234", **profile["values"])

    def test_refusals(self) -> None:
        for values in (None, {}, {"name": "x"}, {"df_limit_ms": "50"}, {"df_limit_ms": float("nan")}, {"df_limit_ms": 0},
                       {"pcr_repetition_limit_ms": 70}, {"psi_profile": "x"}, {"pcr_accuracy_alarm": 1},
                       {"expected_bitrate_bps": 5000}, {"expected_bitrate_bps": True}, {"bitrate_tolerance_percent": 101}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                profiles.clean_values(values)
        for record in ({"id": "x", "values": {"df_limit_ms": 50}}, {"id": "dvb"}, {"v": 2, "id": "dvb"}):
            with self.assertRaises(ValueError):
                cs.merge(cs.empty(), {"profile": record})
        self.assertIsNone(cs.merge(cs.empty(), {"profile": None})["profile"])


class LearnTest(unittest.TestCase):
    def test_normal_day(self) -> None:
        result = propose(rows(50_000))
        self.assertTrue(result["enough"])
        self.assertEqual(result["values"], {"expected_bitrate_bps": 8_000_000, "bitrate_tolerance_percent": 5.0,
                                            "df_limit_ms": 50.0, "pcr_jitter_limit_ms": 25.0, "pcr_repetition_limit_ms": 40.0})
        self.assertEqual(result["warnings"], [])
        self.assertEqual(profiles.clean_values(result["values"]), result["values"])

    def test_down_time_and_faults_are_left_out(self) -> None:
        # 2 h normal, then an outage with short good stretches inside (part of the Down time), a lone error second, normal again
        data = rows(7200)
        t = SINCE + 7201
        data += rows(600, t, bitrate=0.0, flags=ss.NO_SIGNAL)
        data += rows(5, t + 600, bitrate=2e6, df=900.0, jitter=400.0, pcr=300.0)      # too short to end Down
        data += rows(600, t + 605, bitrate=0.0, flags=ss.NO_SIGNAL)
        data += rows(100, t + 1205)                                                  # good again
        data += rows(1, t + 1305, df=900.0, flags=ss.ERRORED)
        data += rows(1, t + 1306, df=900.0, flags=None)
        data += rows(1, t + 1307, df=900.0, flags=ss.MONITOR)
        data += rows(7100, t + 1308)
        result = propose(data)
        self.assertEqual(result["samples"], {"total": len(data), "used": 14400, "down": 1205, "fault": 2, "not_measured": 1})
        self.assertEqual(result["values"], propose(rows(14400))["values"])
        self.assertTrue(any("Down" in w for w in result["warnings"]))

    def test_down_that_started_before_the_window(self) -> None:
        data = rows(20, SINCE - 19, bitrate=0.0, flags=ss.NO_SIGNAL) + rows(5, SINCE + 1, df=900.0) \
            + rows(20, SINCE + 6, bitrate=0.0, flags=ss.NO_SIGNAL)
        self.assertEqual(propose(data)["samples"], {"total": 25, "used": 0, "down": 25, "fault": 0, "not_measured": 0})

    def test_not_enough(self) -> None:
        for data in ([], rows(3599), rows(20_000, flags=None)):
            result = propose(data)
            self.assertEqual((result["enough"], result["values"]), (False, {}))

    def test_srt_and_variable_bitrate(self) -> None:
        data = rows(20_000, df=None, jitter=None)
        data += rows(20_000, SINCE + 20_001, bitrate=1e6, df=None, jitter=None)
        result = propose(data)
        self.assertEqual(result["values"], {"pcr_repetition_limit_ms": 40.0})
        self.assertTrue(any("bitrate" in w for w in result["warnings"]))


class RouteTest(unittest.TestCase):
    """The handler the server runs over a real MonitorManager (the input is disabled: no receiver is started)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.json"
        path.write_text(json.dumps({"capture_dir": tmp.name + "/c", "database": tmp.name + "/t.db", "streams": [
            {"id": "a", "name": "A", "url": "udp://127.0.0.1:47001", "enabled": False},
            {"id": "s", "name": "S", "url": "srt://192.0.2.1:9000", "enabled": False}]}))
        self.manager = MonitorManager(path)
        self.addCleanup(self.manager.store.db.close)
        self.addCleanup(self.manager.stop)
        handler = type("H", (app.ExtApiHandler,), {"manager": self.manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.path = path

    def call(self, method: str, path: str, body=None, content_type="application/json"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}{path}", method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": content_type} if body is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def saved(self, ident: str = "a") -> dict:
        return next(s for s in json.loads(self.path.read_text())["streams"] if s["id"] == ident)

    def test_list_matches_the_fixture(self) -> None:
        self.assertEqual(self.call("GET", "/api/channel-profiles"), (200, FIXTURE["list"]))

    def test_apply_a_profile(self) -> None:
        status, before = self.call("GET", "/api/channel-profiles/a")
        self.assertEqual(status, 200)
        self.assertEqual(before, FIXTURE["get"])
        values = profiles.PROFILES[0]["values"]
        status, after = self.call("POST", "/api/channel-profiles/a", {"revision": 0, "profile": "dvb", "values": values})
        self.assertEqual(status, 200, after)
        self.assertEqual({k: after["current"][k] for k in values}, values)
        self.assertEqual({k: self.saved()[k] for k in values}, values)
        self.assertEqual((after["revision"], after["record"]["id"], after["differs"]), (1, "dvb", []))
        self.assertEqual(set(after), set(FIXTURE["post_response"]))
        self.assertEqual(after["changed"], FIXTURE["post_response"]["changed"])
        self.assertNotIn("profile", self.saved())                       # rule 5: no new key in streams[]
        self.assertEqual(self.saved()["name"], "A")
        # an edit of the input afterwards shows as a difference
        self.manager.save_stream({"id": "a", "df_limit_ms": 70.0})
        self.assertEqual(self.call("GET", "/api/channel-profiles/a")[1]["differs"], ["df_limit_ms"])
        # nothing to change: the input is not saved again (no receiver restart)
        again = self.call("POST", "/api/channel-profiles/a", {"revision": 1, "profile": "dvb", "values": {"psi_profile": "dvb"}})[1]
        self.assertEqual(again["changed"], [])

    def test_learn_preview_equals_saved(self) -> None:
        now = time.time()
        for i in range(4000):
            self.manager.store.metric("a", {"sampled_at": now - 4000 + i, "bitrate_bps": 5_432_100.0, "packets": 1, "cc_errors": 0,
                                            "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 30.0,
                                            "ses_flags": 0, "network": {"df_ms": 90.0, "pcr_oj_ms": 3.0}})
        status, learned = self.call("GET", "/api/learn-normal/a?hours=24")
        self.assertEqual(status, 200, learned)
        self.assertEqual(set(learned), set(FIXTURE["learn"]))
        self.assertEqual(learned["values"]["df_limit_ms"], 135.0)
        self.assertEqual(self.saved().get("expected_bitrate_bps", 0), 0)    # learning saves nothing
        status, after = self.call("POST", "/api/channel-profiles/a", {
            "revision": 0, "profile": "learned", "values": learned["values"],
            "learned": {"hours": 24, "used_seconds": learned["samples"]["used"]}})
        self.assertEqual(status, 200, after)
        self.assertEqual({k: after["current"][k] for k in learned["values"]}, learned["values"])
        self.assertEqual({k: self.saved()[k] for k in learned["values"]}, learned["values"])
        self.assertEqual(self.call("GET", "/api/channel-settings/a")[1]["settings"]["profile"]["learned"],
                         {"hours": 24, "used_seconds": 4000})

    def test_srt_values_that_are_not_checked(self) -> None:
        self.assertEqual(self.call("GET", "/api/channel-profiles/s")[1]["not_checked"], list(profiles.UDP_ONLY))

    def test_refusals_change_nothing(self) -> None:
        before = self.path.read_text()
        ok = {"revision": 0, "profile": "dvb", "values": {"df_limit_ms": 60}}
        self.assertEqual(self.call("GET", "/api/channel-profiles/zz")[0], 404)
        self.assertEqual(self.call("GET", "/api/learn-normal/zz")[0], 404)
        self.assertEqual(self.call("GET", "/api/learn-normal/a?hours=169")[0], 400)
        self.assertEqual(self.call("POST", "/api/channel-profiles/zz", ok)[0], 404)
        self.assertEqual(self.call("POST", "/api/channel-profiles/a", {**ok, "revision": 3})[0], 409)
        self.assertEqual(self.call("POST", "/api/channel-profiles/a", {**ok, "values": {"name": "x"}})[0], 400)
        self.assertEqual(self.call("POST", "/api/channel-profiles/a", ok, "text/plain")[0], 400)
        self.assertEqual(self.path.read_text(), before)


if __name__ == "__main__":
    unittest.main()
