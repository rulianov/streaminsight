"""2.5.0 channel history (`/api/channels/history`): the pieces, and the single application from samples to the answer.
The PostgreSQL form is compared with it in services/metrics-service/tests/test_channel_history.py."""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import app, service_state as ss
from streamscope.reporting import channel_history as ch
from streamscope.reporting.api import ReportService

from tests.r2_2.reports.test_docker import Manager, roll, samples

SINCE, UNTIL = 100_000.0, 103_600.0
EXAMPLE = Path(__file__).resolve().parents[1] / "fixtures" / "channels_history.json"


def states(items):
    return [(round(a - SINCE), round(b - SINCE), state, cause) for a, b, state, cause in items]


def assert_covers(test, items, since, until):
    test.assertEqual((items[0][0], items[-1][1]), (since, until))
    for before, after in zip(items, items[1:]):
        test.assertEqual(before[1], after[0])
    for start, end, state, cause in items:
        test.assertLess(start, end)
        test.assertIn(state, ("ok", "degraded", "down", "unknown"))
        test.assertEqual(bool(cause), state in ("degraded", "down"))
        test.assertTrue(not cause or cause in ss.CAUSE_ORDER)


class Pieces(unittest.TestCase):
    def test_down_degraded_unknown_and_ok(self):
        known = [(SINCE - 900, SINCE + 2000), (SINCE + 2600, UNTIL)]
        severe = [(SINCE + 100, SINCE + 104, ss.HEAVY_LOSS), (SINCE + 500, SINCE + 560, ss.NO_AUDIO)]
        items = ch.pieces(known, severe, SINCE, UNTIL)
        assert_covers(self, items, SINCE, UNTIL)
        self.assertEqual(states(items), [
            (0, 100, "ok", ""), (100, 104, "degraded", "HEAVY_LOSS"), (104, 500, "ok", ""),
            (500, 560, "down", "NO_AUDIO"), (560, 2000, "ok", ""), (2000, 2600, "unknown", ""), (2600, 3600, "ok", "")])

    def test_ten_severe_seconds_are_down_nine_are_not(self):
        for seconds, state in ((9, "degraded"), (10, "down")):
            items = ch.pieces([(SINCE, UNTIL)], [(SINCE + 50, SINCE + 50 + seconds, ss.NO_SIGNAL)], SINCE, UNTIL)
            self.assertEqual(items[1][2:], [state, "NO_SIGNAL"])

    def test_down_from_before_the_window(self):
        items = ch.pieces([(SINCE - 900, UNTIL)], [(SINCE - 60, SINCE + 5, ss.NO_SIGNAL)], SINCE, UNTIL)
        self.assertEqual(states(items)[0], (0, 5, "down", "NO_SIGNAL"))

    def test_overlapping_flags_and_intervals_are_joined(self):
        items = ch.pieces([(SINCE, UNTIL)], [(SINCE + 10, SINCE + 40, 1), (SINCE + 20, SINCE + 30, ss.NO_PAT)],
                          SINCE, UNTIL)
        self.assertEqual(states(items)[1], (10, 40, "down", "NO_SIGNAL"))

    def test_nothing_measured_is_not_listed_and_a_short_unknown_end_is_closed(self):
        self.assertIsNone(ch.pieces([], [], SINCE, UNTIL))
        self.assertIsNone(ch.pieces([(SINCE - 900, SINCE)], [], SINCE, UNTIL))
        self.assertEqual(states(ch.pieces([(SINCE, UNTIL - 4)], [], SINCE, UNTIL)), [(0, 3600, "ok", "")])
        self.assertEqual(ch.pieces([(SINCE, UNTIL - 60)], [], SINCE, UNTIL)[-1][2], "unknown")

    def test_a_flapping_channel_is_bounded(self):
        severe = [(SINCE + i, SINCE + i + 1, ss.HEAVY_LOSS) for i in range(0, 3600, 2)]
        doc = ch.document({"a": ([(SINCE, UNTIL)], severe), "b": ([(SINCE, UNTIL)], [])}, 1, SINCE, UNTIL)
        self.assertEqual(doc["coarsened"], ["a"])
        self.assertLessEqual(len(doc["channels"]["a"]), ch.MAX_PIECES)
        assert_covers(self, doc["channels"]["a"], SINCE, UNTIL)
        self.assertEqual(doc["channels"]["a"][0][2:], ["degraded", "HEAVY_LOSS"])

    def test_parse(self):
        self.assertEqual(ch.parse({}), (24, None))
        self.assertEqual(ch.parse({"hours": "168", "ids": "a,b"}), (168, ["a", "b"]))
        for bad in ("0", "169", "1.5", "-1", "x", "²"):
            with self.assertRaises(ValueError):
                ch.parse({"hours": bad})

    def test_the_example_for_the_pages_is_valid(self):
        doc = json.loads(EXAMPLE.read_text())
        self.assertEqual(sorted(doc), ["channels", "coarsened", "hours", "since", "until", "v"])
        for items in doc["channels"].values():
            assert_covers(self, items, doc["since"], doc["until"])


class Docker(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-50-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.manager = Manager(self.tmp)
        self.addCleanup(self.manager.store.db.close)
        self.now = float(int(time.time()))
        self.first = self.now - 7000
        samples(self.manager, self.first, 7000, silent=range(1000, 1060), no_sound=range(5000, 5030))
        self.service = ReportService(self.manager)

    def check(self, doc):
        items = doc["channels"]["a"]
        assert_covers(self, items, doc["since"], doc["until"])
        bad = [(round(a - self.first), round(b - self.first), state, cause) for a, b, state, cause in items
               if state in ("down", "degraded")]
        for found, want in zip(bad, [(999, 1059, "down", "NO_SIGNAL"), (4999, 5029, "down", "NO_AUDIO")]):
            self.assertEqual(found[2:], want[2:])
            self.assertLessEqual(abs(found[0] - want[0]) + abs(found[1] - want[1]), 2, found)
        self.assertEqual(len(bad), 2)
        self.assertEqual(items[0][2], "unknown")

    def test_live_tail_and_rolled_up_history_give_the_same_bar(self):
        tail = self.service.channel_history(24, now=self.now)        # nothing rolled up: the last TAIL_MAX_S of raw rows
        self.check(tail)
        roll(self.service, self.now)
        self.check(self.service.channel_history(24, now=self.now))
        self.assertEqual(self.service.channel_history(24, ids=["nobody"], now=self.now)["channels"], {})

    def test_the_route_of_the_single_application(self):
        self.manager.reports = self.service
        handler = type("H", (app.ExtApiHandler,), {"manager": self.manager, "log_message": lambda *a: None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}{ch.PATH}"
        with urllib.request.urlopen(url + "?hours=3") as response:
            doc = json.load(response)
        self.assertEqual((doc["v"], doc["hours"], doc["until"] - doc["since"]), (1, 3, 10800.0))
        self.assertIn("a", doc["channels"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(url + "?hours=1000")
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
