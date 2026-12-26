"""A channel created again with the id of a deleted one does not inherit its measurements (share page, "learn normal",
history, episode counts)."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from streamscope import channel_metrics, profiles, share
from streamscope.monitor import MonitorManager
from streamscope.reporting import channel_history as ch


def sample(ts: float) -> dict:
    return {"sampled_at": ts, "bitrate_bps": 5e6, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
            "pcr_interval_max_ms": 30.0, "ses_flags": 0, "network": {}}


class SingleApplication(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.json"
        path.write_text(json.dumps({"capture_dir": tmp.name + "/c", "database": tmp.name + "/t.db", "streams": [
            {"id": "a", "name": "A", "url": "udp://127.0.0.1:47001", "enabled": False}]}))
        self.manager = MonitorManager(path)
        self.addCleanup(self.manager.store.db.close)
        self.addCleanup(self.manager.stop)
        self.now = time.time()
        for i in range(600):
            self.manager.store.metric("a", sample(self.now - 1200 + i))

    def test_share_history_and_learn_normal_start_at_the_deletion(self) -> None:
        source = share.MonitorSource(self.manager)
        samples = profiles._Monitor(self.manager).samples
        self.assertIn("a", source.history(1, ["a"])["channels"])
        self.assertEqual(len(samples("a", 0, self.now)), 600)
        ch.mark_removed(self.manager, ["a"], self.now - 300)             # deleted, then added again
        self.assertEqual(source.history(1, ["a"])["channels"], {})
        self.assertEqual(samples("a", 0, self.now), [])
        for i in range(60):
            self.manager.store.metric("a", sample(self.now - 100 + i))
        self.assertEqual([p[2] for p in source.history(1, ["a"])["channels"]["a"]][:2], ["unknown", "ok"])
        self.assertEqual(len(samples("a", 0, self.now)), 60)


class Episodes(unittest.TestCase):
    def test_runs_and_rows_of_the_predecessor_are_not_counted(self) -> None:
        now, gone = 100_000.0, {"a": 99_000.0}
        run = lambda last: {"stream_id": "a", "first_ts": last - 5, "last_ts": last}        # noqa: E731
        self.assertEqual(channel_metrics.count_runs([run(98_995), run(99_500)], now, gone), {"a": [0, 1]})
        row = lambda end, active=False: {"stream_id": "a", "class": "viewer", "end": end, "active": active}   # noqa: E731
        rows = [row(99_020), row(99_600), row(None, True)]
        self.assertEqual(channel_metrics.count_rows(rows, gone), {"a": [1, 2]})
        self.assertEqual(channel_metrics.count_rows(rows), {"a": [1, 3]})


if __name__ == "__main__":
    unittest.main()
