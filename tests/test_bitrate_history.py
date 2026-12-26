import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from streamscope.monitor import MonitorManager, StreamWorker
from streamscope.store import Store


def manager_with(store, workers=None):
    manager = MonitorManager.__new__(MonitorManager)
    manager.store, manager.workers = store, workers or {}
    return manager


def add_second(store, ts, bps, stream="hallmark"):
    store.db.execute(
        "INSERT INTO metrics(ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,rtp_loss,pcr_interval_max_ms) "
        "VALUES(?,?,?,0,0,0,0,0,0)", (ts, stream, bps))


class BitrateHistoryTests(unittest.TestCase):
    def test_long_window_keeps_short_outage_as_bucket_minimum(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "s.db")
            base = 1_700_000_000 - 1_700_000_000 % 3600
            for t in range(base, base + 7200):
                add_second(store, t, 0.0 if base + 3000 <= t < base + 3040 else 20e6)
            for minute in range(base, base + 7200, 60):
                store.pid_metrics("hallmark", minute + 30, {1000: 18e6, 1001: 2e6})
            store.db.commit()
            result = manager_with(store).bitrate_history("hallmark", 7200, base, base + 7200)
            self.assertEqual(result["resolution_s"], 60)
            outage = [s for s in result["samples"] if s["ts_min"] == 0]
            self.assertEqual(len(outage), 1)
            self.assertLess(outage[0]["ts"], 20e6 * 0.4)
            self.assertEqual(outage[0]["ts_max"], 20e6)
            self.assertTrue(all(s["pids"] for s in result["samples"]))
            store.db.close()

    def test_recent_window_fills_before_receiver_restart(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "s.db")
            now = time.time()
            restart = now - 300
            for t in range(int(now - 900), int(restart)):
                add_second(store, t, 0.0 if t > restart - 40 else 20e6)
            store.db.commit()
            live = [{"t": t, "ts": 20_000_000, "pids": {1000: 18_000_000}} for t in range(int(restart), int(now))]
            worker = SimpleNamespace(bitrate_history=lambda seconds: {"resolution_s": 1, "samples": list(live), "names": {}})
            result = manager_with(store, {"hallmark": worker}).bitrate_history("hallmark", 900, now - 900, now)
            stored = [s for s in result["samples"] if s.get("stored")]
            self.assertEqual(result["stored_samples"], len(stored))
            self.assertGreater(len(stored), 550)
            self.assertTrue(any(s["ts"] == 0 for s in stored))
            self.assertLess(stored[-1]["t"], live[0]["t"])
            self.assertEqual(len(result["samples"]), len(stored) + len(live))
            # Fully covered by live history: nothing is read from storage.
            covered = manager_with(store, {"hallmark": worker}).bitrate_history("hallmark", 200, now - 200, now)
            self.assertEqual(covered["stored_samples"], 0)
            store.db.close()

    def test_idle_sample_records_zero_while_reconnecting(self):
        recorded, history = [], []
        worker = SimpleNamespace(
            last_sample={"bitrate_bps": 20e6, "packets": 5, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0,
                         "rtp_loss": 0, "pcr_interval_max_ms": 40, "pid_bitrate": {1000: 1}, "df_ms": 3.0,
                         "network": {"df_ms": 3.0}, "srt": {"connected": True}},
            socket_drops=0, config=SimpleNamespace(id="hallmark"),
            store=SimpleNamespace(metric=lambda sid, s: recorded.append((sid, s))),
            _history=history.append,
            _listed_pids=lambda: (set(), set()), _track=lambda ts, flags, *pids: flags,
        )
        StreamWorker._idle_sample(worker)
        sid, sample = recorded[0]
        self.assertEqual((sid, sample["bitrate_bps"], sample["pid_bitrate"], sample["srt"]), ("hallmark", 0.0, {}, None))
        self.assertEqual(sample["ses_flags"], 1)           # 2.2.0: no signal
        self.assertIsNone(sample["df_ms"])
        self.assertEqual(history[0]["bitrate_bps"], 0.0)
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "s.db")
            store.metric("hallmark", sample)
            self.assertEqual(store.db.execute("SELECT bitrate_bps FROM metrics").fetchone()[0], 0.0)
            store.db.close()


if __name__ == "__main__":
    unittest.main()
