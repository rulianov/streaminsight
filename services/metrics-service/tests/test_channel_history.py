"""2.5.0 `GET /api/channels/history` on PostgreSQL. Needs MS_TEST_DB_URL."""
from __future__ import annotations

import time
import unittest

from metrics_service import channels, reports
from metrics_service import schema as S
from metrics_service.spike import load_ops

from .helpers import PG_URL, scratch_store

NO_AUDIO = 64


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class History(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()
        self.now = float(int(time.time()))
        self.seq = 0

    def tearDown(self):
        self.store.drop_schema()
        self.store.close_pool()

    def load(self, source: str, first: float, seconds: int, silent=range(0), no_sound=range(0)) -> None:
        ops = []
        for i in range(seconds):
            row = {c: 0 for c in S.ROW_COLUMNS}
            row.update(ts=first + i, bitrate_bps=0.0 if i in silent else 1e6, pcr_interval_max_ms=30.0,
                       ses_flags=1 if i in silent else NO_AUDIO if i in no_sound else 0)
            for c in S.NETWORK_COLUMNS:
                row[c] = None
            self.seq += 1
            ops.append({"op": "sample", "origin": 1, "source_id": source, "ts": first + i, "row": row, "srt": None,
                        "active": True, "boot": "", "seq": self.seq})
        load_ops(self.store, ops)

    def bad(self, doc, source, first):
        items = doc["channels"][source]
        self.assertEqual((items[0][0], items[-1][1]), (doc["since"], doc["until"]))
        self.assertTrue(all(a[1] == b[0] for a, b in zip(items, items[1:])))
        return [(round(a - first), round(b - first), state, cause) for a, b, state, cause in items
                if state in ("down", "degraded")]

    def test_live_tail_and_rolled_up_history_give_the_same_bar(self):
        first = self.now - 5400
        self.load("A", first, 5400, silent=range(1000, 1060), no_sound=range(4000, 4030))
        self.load("B", self.now - 600, 600)
        tail = reports.channel_history_data(self.store, 24, now=self.now)
        # rolled up to about an hour ago, then again with the live rollup at now: both halves of a bar
        first_cursor = reports.ReportRollup(self.store, clock=lambda: self.now - 2700)
        first_cursor.run(60)
        partly = reports.channel_history_data(self.store, 24, now=self.now)
        reports.ReportRollup(self.store, clock=lambda: self.now).run(60)
        rolled = reports.channel_history_data(self.store, 24, now=self.now)
        for doc in (tail, partly, rolled):
            found = self.bad(doc, "A", first)
            self.assertEqual([f[2:] for f in found], [("down", "NO_SIGNAL"), ("down", "NO_AUDIO")])
            for (a, b, *_), (x, y) in zip(found, ((999, 1059), (3999, 4029))):
                self.assertLessEqual(abs(a - x) + abs(b - y), 2, found)
            self.assertEqual([p[2] for p in doc["channels"]["B"]], ["unknown", "ok"])
        self.assertEqual(list(reports.channel_history_data(self.store, 24, ["B", "none"], now=self.now)["channels"]), ["B"])

    def test_a_deleted_channel_is_not_listed_and_a_new_one_starts_its_own_bar(self):
        self.load("A", self.now - 1200, 1200)
        self.load("B", self.now - 1200, 1200)
        self.assertEqual(list(reports.channel_history_data(self.store, 1, now=self.now, configured={"B"})["channels"]), ["B"])
        with self.store._conn() as conn:
            channels.mark_removed(conn, "A", self.now - 600)
        items = reports.channel_history_data(self.store, 1, now=self.now)["channels"]["A"]
        self.assertEqual([p[2] for p in items], ["unknown", "ok"])
        self.assertEqual(items[1][0], round(self.now - 600, 1))

    def test_a_hundred_channels(self):
        for n in range(100):
            self.load(f"S{n:03d}", self.now - 1500, 1500, silent=range(100, 130))
        started = time.monotonic()
        doc = reports.channel_history_data(self.store, 24, now=self.now)
        elapsed = time.monotonic() - started
        print(f"\n100 channels with 25 min of raw tail: {elapsed:.2f} s")
        self.assertEqual(len(doc["channels"]), 100)
        self.assertLess(elapsed, 10.0)


if __name__ == "__main__":
    unittest.main()
