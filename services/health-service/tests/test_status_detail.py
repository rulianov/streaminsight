"""Containers C3 (SOURCE_DETAIL merged into /api/status) and the cycle 23 W4 /api/status fields (cc_errors_15m, sync_errors_15m,
telemetry_drops_recent, server_time, lite) plus server_time_zone. Pure parts run without a database; the HTTP part needs HS_TEST_DB_URL."""
from __future__ import annotations

import threading
import unittest

from health_service.api import serve_http
from health_service.selection import ErrorWindows, SourceFeed, compose, merge_detail

from .fakes import cr
from .helpers import Stack, needs_db
from .test_api import Client

NOW = 1_800_000_000.0
PIDS = {str(p): 100 + p for p in range(300)}


def big_state(published_at: float = NOW, **kw):
    """An over-size probe state as probe-worker publishes it: per-PID detail dropped, `truncated`, a pointer to SOURCE_DETAIL."""
    return {"engine_hint": "probe", "active": True, "shadow": False, "published_at": published_at, "status": "running", "name": "Big",
            "enabled": True, "metrics": {"bitrate_bps": 5e7, "cc_errors": 7, "sync_errors": 0}, "truncated": True,
            "detail": {"bucket": "SOURCE_DETAIL", "key": "ls-big", "published_at": published_at}, **kw}


def detail(published_at: float = NOW, **kw):
    return {"cr_name": "ls-big", "published_at": published_at, "pid_names": {"256": "Video"},
            "metrics": {"pid_packets": PIDS, "pes_timing": {"256": {"pts_gap_ms": 40}}}, **kw}


class Merge(unittest.TestCase):
    def test_merge_puts_the_detail_back_and_drops_truncated(self):
        out = merge_detail(big_state(), detail())
        self.assertEqual(out["metrics"]["pid_packets"], PIDS)
        self.assertEqual(out["metrics"]["pes_timing"], {"256": {"pts_gap_ms": 40}})
        self.assertEqual(out["pid_names"], {"256": "Video"})
        self.assertEqual(out["metrics"]["bitrate_bps"], 5e7)
        self.assertNotIn("truncated", out)

    def test_a_detail_of_another_publish_is_never_mixed_in(self):
        state = big_state()
        self.assertIs(merge_detail(state, detail(published_at=NOW - 1)), state)
        self.assertIs(merge_detail(state, None), state)
        small = {k: v for k, v in big_state().items() if k not in ("truncated", "detail")}
        self.assertIs(merge_detail(small, detail()), small)

    def test_a_cut_detail_keeps_truncated(self):
        out = merge_detail(big_state(), detail(truncated=True, metrics={"pid_packets": PIDS}))
        self.assertTrue(out["truncated"])
        self.assertEqual(out["metrics"]["pid_packets"], PIDS)
        self.assertNotIn("pes_timing", out["metrics"])

    def test_compose_merges_and_hides_the_pointer(self):
        feed = SourceFeed(clock=lambda: NOW)
        feed.on_state("ls-big", big_state())
        feed.on_detail("ls-big", detail())
        row = compose([cr("ls-big", "BIG", record="probe", engine="probe")], feed, NOW)[0]
        self.assertEqual(row["kind"], "probe")
        self.assertEqual(row["public"]["metrics"]["pid_packets"], PIDS)
        self.assertNotIn("detail", row["public"])
        self.assertNotIn("truncated", row["public"])
        feed.on_detail("ls-big", None)                                      # expired (TTL 90 s): the state is served as published
        row = compose([cr("ls-big", "BIG", record="probe", engine="probe")], feed, NOW)[0]
        self.assertTrue(row["public"]["truncated"])
        self.assertNotIn("pid_packets", row["public"]["metrics"])


class Errors(unittest.TestCase):
    def test_monolith_rule(self):
        w = ErrorWindows()
        for t, cc in ((NOW - 1000, 1), (NOW - 800, 5), (NOW - 700, 9), (NOW - 600, 2), (NOW - 10, 4)):   # 9 -> 2: a receiver restart
            w.add("k", t, {"cc_errors": cc, "sync_errors": 0})
        self.assertEqual(w.window("k", NOW), {"cc_errors": 4 + 2 + 2, "sync_errors": 0})
        w.add("k", NOW - 10, {"cc_errors": 99})                              # the same publish again: ignored
        self.assertEqual(w.window("k", NOW)["cc_errors"], 8)
        self.assertIsNone(w.window("other", NOW))
        self.assertIsNone(w.window("k", NOW + 2000))


@needs_db
class StatusHttp(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.s.activate()
        self.s.kube.livesources = [cr("ls-big", "BIG", record="probe", engine="probe", position=1), cr("ls-c", "C", enabled=False, position=2)]
        self.s.sync_kube()
        now = self.s.clock()
        self.s.feed.on_state("ls-big", big_state(published_at=now - 300, metrics={"bitrate_bps": 1.0, "cc_errors": 3, "sync_errors": 1}))
        self.s.feed.on_state("ls-big", big_state(published_at=now, metrics={"bitrate_bps": 1.0, "cc_errors": 10, "sync_errors": 1,
                                                                            "pid_packets": {}, "error_pids": [256]}))
        self.s.feed.on_detail("ls-big", detail(published_at=now))
        self.server = serve_http(0, self.s.context())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.c = Client(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.s.close()

    def test_full_and_lite(self):
        status, body, _ = self.c.call("GET", "/api/status")
        self.assertEqual(status, 200, body)
        big, c = body["streams"]
        self.assertEqual(big["metrics"]["pid_packets"], PIDS)
        self.assertEqual((big["cc_errors_15m"], big["sync_errors_15m"]), (7, 0))
        self.assertEqual(big["telemetry_drops_recent"], 0)
        self.assertIn("telemetry_drops_last_at", big)
        self.assertNotIn("cc_errors_15m", c)                                  # disabled: left out, as the monolith
        self.assertEqual(body["server_time_zone"], self.s.context().tz.zone().key)
        status, body, _ = self.c.call("GET", "/api/status?lite=1")
        big = body["streams"][0]
        self.assertTrue(body["lite"])
        self.assertNotIn("pid_packets", big["metrics"])
        self.assertNotIn("error_pids", big["metrics"])
        self.assertNotIn("pid_names", big)
        self.assertEqual(big["metrics"]["pid_active"], len(PIDS))


if __name__ == "__main__":
    unittest.main()
