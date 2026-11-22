"""Cycle 19 WS4 (A-fix-2): long reads run on read-only connections, so they no longer hold `Store.lock`, which every receiver supervisor needs to
store its metrics. A reader slowed down with a progress handler (standing in for the 10.6 s 30-day series on the 6.2 GB lab database) must not
delay `Store.metric()`; with the old single-connection path (forced here) it does."""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from streamscope.store import Store


def row(t):
    return {"sampled_at": t, "bitrate_bps": 1e6, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
            "pcr_interval_max_ms": 0.0}


class Readers(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "db.sqlite")
        with self.store.lock:
            self.store.db.executemany(
                "INSERT INTO metrics(ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,rtp_loss,pcr_interval_max_ms) "
                "VALUES(?,?,?,?,?,?,?,?,?)", [(1000.0 + i, "s", 1e6, 1, 0, 0, 0, 0, 0.0) for i in range(30000)])
            self.store.db.commit()

    def tearDown(self):
        self.store.db.close()
        self.dir.cleanup()

    def slow_series(self, started, done):
        started.set()
        self.store.metric_series("s", 0, 60, until=1e12)
        done.set()

    def slow_down_readers(self):
        """One reader, slowed: 2 ms per 1000 VM steps (the series query then takes well over a second)."""
        self.store.READERS = 1
        with self.store._reading() as db:
            self.assertIsNot(db, self.store.db)
            db.set_progress_handler(lambda: time.sleep(0.002) or 0, 1000)

    def measure_write_during_read(self):
        started, done = threading.Event(), threading.Event()
        t0 = time.monotonic()
        threading.Thread(target=self.slow_series, args=(started, done), daemon=True).start()
        started.wait(2)
        time.sleep(0.2)
        before = time.monotonic()
        self.store.metric("s", row(5e9))
        took = time.monotonic() - before
        done.wait(60)
        return took, time.monotonic() - t0, done.is_set()

    def test_a_slow_read_does_not_block_metric_writes(self):
        self.slow_down_readers()
        took, total, finished = self.measure_write_during_read()
        self.assertTrue(finished)
        self.assertGreater(total, 0.8, "the read must really be slow for this test to mean anything")
        self.assertLess(took, 0.1)

    def test_the_old_path_would_have_blocked(self):
        """Control: without a reader the read falls back to the writer under Store.lock, and the write waits for it."""
        self.store.READERS = 0
        self.store.db.set_progress_handler(lambda: time.sleep(0.002) or 0, 1000)
        try:
            took, total, finished = self.measure_write_during_read()
        finally:
            self.store.db.set_progress_handler(None, 1000)
        self.assertTrue(finished)
        self.assertGreater(took, 0.5)

    def test_readers_see_committed_writes_and_results_are_unchanged(self):
        self.store.metric("s", row(2e9))
        series = self.store.metric_series("s", 1e9, 1, until=3e9)
        self.assertEqual([p["t"] for p in series], [2e9])
        self.store.alarm("s", 1, "CC_error", "x", timestamp=2e9)
        f = {"since": 0, "until": 3e9}
        self.assertEqual([a["code"] for a in self.store.alarm_list(f)], ["CC_error"])
        self.assertEqual(self.store.alarm_facets()["codes"][0]["code"], "CC_error")
        self.store.event("info", "service", "SERVICE_START", "x", timestamp=2e9)
        self.assertEqual(self.store.health_events(1e9)[0]["code"], "SERVICE_START")
        self.assertEqual(self.store.rows("alarms")[0]["code"], "CC_error")

    def test_readers_are_read_only_and_pooled(self):
        import sqlite3
        with self.store._reading() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM metrics")
        self.assertEqual(self.store.reader_count, 1)
        with self.store._reading() as a, self.store._reading() as b:
            self.assertIsNot(a, b)
        self.assertEqual(self.store.reader_count, 2)

    def test_falls_back_to_the_writer_when_no_reader_can_open(self):
        self.store._open_reader = lambda: None
        self.assertEqual(len(self.store.metric_series("s", 0, 3600, until=1e12)), 9)


if __name__ == "__main__":
    unittest.main()
