"""Cycle 19 WS1 + WS4 integration (design A.5 "overflow"): the production chain at small scale.

receiver child side: the real `TelemetryStore` over a bounded queue (8 instead of 256) and a publisher thread writing to a real multiprocessing pipe;
supervisor side: a thread reading that pipe and writing each metric with the real `Store.metric`. Holding `Store.lock` for 3 s stands in for the
65 s production stall: the pipe and the queue fill, metrics are lost and counted; superseded `state` snapshots are not. Then the real `HealthSampler`
(window shortened to 2 s) turns the lifetime counter into a recent loss, logs one TELEMETRY_LOSS event in the real Store and clears the recent count
after the window. (A real `ProcessWorker` child is spawned, so its queue size cannot be patched from a test; this drives the same classes in threads.)"""
import multiprocessing
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path

from streamscope.health import HealthSampler
from streamscope.receiver import TelemetryStore
from streamscope.store import Store

PAD = "x" * 6000          # ~6 KB per event: the 64 KiB pipe holds about ten, as with the production state snapshots


def sample(i):
    return {"sampled_at": time.time(), "bitrate_bps": 1e6, "packets": i, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
            "pcr_interval_max_ms": 0.0, "pad": PAD}


class Overflow(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "db.sqlite")

    def tearDown(self):
        self.store.db.close()
        self.dir.cleanup()

    def test_a_write_stall_loses_metrics_counts_them_and_raises_a_recent_alert_then_clears(self):
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(duplex=False)
        events = queue.Queue(maxsize=8)
        telemetry = TelemetryStore(events)
        written = []

        def publish():
            try:
                while (event := events.get()) is not None:
                    writer.send(event)
            except (BrokenPipeError, OSError):
                pass

        def supervise():
            try:
                while True:
                    kind, args, kwargs = reader.recv()
                    if kind == "metric":
                        self.store.metric(*args, **kwargs)
                        written.append(args[1]["packets"])
            except (EOFError, OSError):
                pass

        threads = [threading.Thread(target=publish, daemon=True), threading.Thread(target=supervise, daemon=True)]
        for t in threads:
            t.start()
        with self.store.lock:                                               # the stall: a long read under the global lock (pre-cycle-19 Store)
            for i in range(60):
                telemetry.emit("metric", "in1", sample(i))
                telemetry.emit("state", {"pad": PAD})
                time.sleep(0.05)
        lost = telemetry.dropped
        self.assertGreater(lost, 0, "the stall must overflow the queue")
        self.assertEqual(lost, telemetry.dropped_by_kind.get("metric", 0), "lost state snapshots are superseded and not counted")
        self.assertGreater(telemetry.dropped_by_kind.get("state", 0), 0)
        events.put(None)
        threads[0].join(5)
        writer.close()
        threads[1].join(5)
        self.assertEqual(len(written) + lost, 60)                          # every metric is either stored or counted as lost

        rows = [{"id": "in1", "telemetry_drops": 0}]
        sampler = HealthSampler({}, store=self.store, receivers=lambda: rows, telemetry_window_s=2.0)
        sampler._detect_telemetry(sampler.observe_receivers(time.time()))
        rows[0]["telemetry_drops"] = lost
        sampler._detect_telemetry(sampler.observe_receivers(time.time()))
        self.assertEqual(sampler.telemetry.recent("in1", time.time()), lost)
        logged = [e for e in self.store.health_events(0) if e["code"] == "TELEMETRY_LOSS"]
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["message"], f"in1: {lost} receiver update(s) lost; StreamInsight did not read the receiver's telemetry in time")
        self.assertEqual((logged[0]["severity"], logged[0]["source"]), ("warning", "receiver"))
        time.sleep(2.2)
        sampler._detect_telemetry(sampler.observe_receivers(time.time()))
        self.assertEqual(sampler.telemetry.recent("in1", time.time()), 0)
        self.assertIsNotNone(sampler.telemetry.last_at("in1"))


if __name__ == "__main__":
    unittest.main()
