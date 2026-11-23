"""0.17.3: Disarm and Stop update the supervisor's input snapshot at once, and a state snapshot taken by the receiver
before the command (still in flight on the telemetry pipe) does not bring the armed trigger or the recording back.
Before: the card kept showing ARMED with a Disarm button after a successful disarm."""
import time
import unittest
from types import SimpleNamespace

from streamscope import receiver

ARMED = {"alarm": True, "rearm": True, "fired": 0}


def supervisor():
    worker = receiver.ProcessWorker.__new__(receiver.ProcessWorker)  # no child process: only the snapshot logic
    worker.lock = receiver.threading.RLock()
    worker.control_at = 0.0
    worker.snapshot = {"status": "running", "recording": None, "trigger": dict(ARMED)}
    worker.described_path = None
    worker.trigger_meta = None
    worker._describe_trigger_recording = lambda recording: None
    return worker


class DisarmSnapshot(unittest.TestCase):
    def test_disarm_clears_the_trigger_at_once(self):
        worker = supervisor()
        worker._call = lambda method, *a, **k: None
        self.assertIsNone(worker.disarm_trigger())
        self.assertIsNone(worker.trigger)

    def test_a_snapshot_taken_before_the_disarm_does_not_re_arm(self):
        worker = supervisor()
        taken = time.time()
        worker._call = lambda method, *a, **k: None
        worker.disarm_trigger()
        worker._event("state", ({"status": "running", "recording": None, "trigger": dict(ARMED), "snapshot_at": taken - 0.1,
                                 "metrics": {"x": 1}},), {})
        self.assertIsNone(worker.trigger)
        self.assertEqual(worker.snapshot["metrics"], {"x": 1})  # the rest of the stale snapshot still applies

    def test_a_newer_snapshot_applies(self):
        worker = supervisor()
        worker._call = lambda method, *a, **k: None
        worker.disarm_trigger()
        worker._event("state", ({"status": "running", "recording": None, "trigger": dict(ARMED),
                                 "snapshot_at": time.time() + 1},), {})
        self.assertEqual(worker.trigger, ARMED)  # armed again later (e.g. from another browser)

    def test_stop_clears_the_recording_at_once(self):
        worker = supervisor()
        worker.snapshot["recording"] = {"name": "x.ts"}
        worker._call = lambda method, *a, **k: {"name": "x.ts"}
        worker.stop_recording()
        self.assertIsNone(worker.recording)


if __name__ == "__main__":
    unittest.main()
