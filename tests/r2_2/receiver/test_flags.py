"""Release 2.2.0 package 2A: the receiver classifies every second and publishes it (plan sections 3.1, 3.2, 4.0)."""
from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from streamscope import channel_status, monitor
from streamscope.monitor import MonitorManager, StreamConfig, StreamWorker
from streamscope.receiver import ProcessWorker
from streamscope.service_state import NO_AUDIO, NO_PMT, NO_SIGNAL, NO_VIDEO, PARTIAL
from streamscope.store import Store

from .synth import AUDIO, AUDIO2, AUDIO_B, VIDEO, VIDEO_B, Mux, lossy

SLOTS_PER_READ = 5              # 100 ms of stream per read


class Recorder:
    """The store a receiver writes to, keeping the samples."""

    def __init__(self) -> None:
        self.samples: list[dict] = []
        self.alarms: list[tuple] = []

    def metric(self, stream_id, sample) -> None:
        self.samples.append(sample)

    def alarm(self, stream_id, priority, code, message, **kwargs) -> None:
        self.alarms.append((code, message))

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now

    monotonic = time


class Run:
    """A StreamWorker receiving a synthetic stream on a simulated clock, through its real receive loop."""

    def __init__(self, test: unittest.TestCase, store=None, **mux) -> None:
        self.clock, self.mux, self.store = Clock(), Mux(**mux), store or Recorder()
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        patch = mock.patch.object(monitor, "time", self.clock)
        patch.start()
        test.addCleanup(patch.stop)
        self.worker = StreamWorker(StreamConfig("a", "Channel A", "srt://192.0.2.1:9000"), self.store, Path(directory.name))
        self.worker.status = "running"

    def play(self, seconds: float, *, silent: bool = False, ratio: float = 0.0, rng=None, **faults) -> None:
        reads = [round(seconds * 10)]

        def read():
            self.clock.now += 0.1
            reads[0] -= 1
            units = []
            for _ in range(SLOTS_PER_READ):
                packets = self.mux.packets(**faults)
                if not silent:
                    units.append((b"".join(lossy(packets, ratio, rng) if ratio else packets), None))
            return units

        self.worker._receive(read, None, lambda: "done" if reads[0] <= 0 else None)

    def flags(self) -> list[int]:
        return [sample["ses_flags"] for sample in self.store.samples]

    def channel(self) -> dict:
        return channel_status.derive(self.worker.state(), self.clock.now)


class ReceiverFlagTests(unittest.TestCase):
    def test_clean_stream_is_ok(self) -> None:
        run = Run(self, audio_tracks=2)
        run.play(15)
        self.assertEqual(set(run.flags()), {0})
        service = run.worker.state()["service"]
        self.assertEqual((service["state"], service["flags"], service["tracks"]), ("up", 0, {"video": [0, 1], "audio": [0, 2]}))
        self.assertEqual(run.channel()["state"], "ok")

    def test_all_sound_removed_is_down_after_ten_seconds_and_ok_after_return(self) -> None:
        run = Run(self)
        run.play(15)
        run.play(5, drop=(AUDIO,))
        channel = run.channel()
        self.assertEqual((channel["state"], channel["cause"], channel["basis"]), ("degraded", "NO_AUDIO", "flags"))
        run.play(6, drop=(AUDIO,))
        channel = run.channel()
        self.assertEqual((channel["state"], channel["cause"]), ("down", "NO_AUDIO"))
        run.play(12)
        self.assertEqual(run.channel()["state"], "ok")
        self.assertTrue({NO_AUDIO} <= set(run.flags()))

    def test_one_of_two_sound_tracks_is_partial(self) -> None:
        run = Run(self, audio_tracks=2)
        run.play(12)
        run.play(30, drop=(AUDIO2,))
        channel = run.channel()
        self.assertEqual((channel["state"], channel["cause"]), ("degraded", "PARTIAL"))
        self.assertIn("1 of 2 sound tracks", channel["sentence"])
        self.assertEqual(run.flags()[-1], PARTIAL)

    def test_picture_and_pmt_removed(self) -> None:
        for dropped, bit in ((VIDEO, NO_VIDEO), ("pmt", NO_PMT)):
            with self.subTest(dropped=dropped):
                run = Run(self)
                run.play(12)
                run.play(15, drop=(dropped,))
                self.assertTrue(run.flags()[-1] & bit)
                self.assertEqual(run.channel()["state"], "down")

    def test_multi_program_one_lost_program_is_partial_all_sound_is_severe(self) -> None:
        run = Run(self, programs=2)
        run.play(5)
        run.play(5, drop=(VIDEO_B, AUDIO_B))
        self.assertEqual(run.flags()[-1], PARTIAL)
        run.play(5, drop=(AUDIO, AUDIO_B))
        self.assertEqual(run.flags()[-1], NO_AUDIO)

    def test_nothing_arriving_is_no_signal_with_all_tracks_missing(self) -> None:
        run = Run(self)
        run.play(12)
        run.play(15, silent=True)
        self.assertEqual(run.flags()[-1], NO_SIGNAL)
        service = run.worker.state()["service"]
        self.assertEqual((service["state"], service["tracks"]["audio"]), ("down", [1, 1]))

    def test_one_percent_loss_degrades_and_heavy_loss_is_down(self) -> None:
        run, rng = Run(self, filler=20), random.Random(3)
        run.play(12)
        run.play(20, ratio=0.01, rng=rng)
        self.assertEqual(run.channel()["state"], "degraded")
        run.play(20, ratio=0.5, rng=rng)
        channel = run.channel()
        self.assertEqual(channel["state"], "down")

    def test_idle_samples_while_reconnecting_reach_down(self) -> None:
        run = Run(self)
        run.play(12)
        for _ in range(12):
            run.clock.now += 1.0
            run.worker._idle_sample()
        self.assertEqual(run.flags()[-1], NO_SIGNAL)
        self.assertEqual(run.worker.state()["service"]["state"], "down")


class StoredFlagTests(unittest.TestCase):
    def test_flags_are_stored_and_null_when_not_measured(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "s.db")
            row = {"sampled_at": 1.0, "bitrate_bps": 0, "packets": 0, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0,
                   "rtp_loss": 0, "pcr_interval_max_ms": 0}
            store.metric("a", {**row, "ses_flags": 64})
            store.metric("a", {**row, "sampled_at": 2.0})
            self.assertEqual([r[0] for r in store.db.execute("SELECT ses_flags FROM metrics ORDER BY ts")], [64, None])
            store.db.close()

    def test_an_older_database_gains_the_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "s.db"
            store = Store(path)
            store.db.execute("ALTER TABLE metrics DROP COLUMN ses_flags")
            store.db.commit()
            store.db.close()
            store = Store(path)
            self.assertIn("ses_flags", {r[1] for r in store.db.execute("PRAGMA table_info(metrics)")})
            store.db.close()


class ManagerTests(unittest.TestCase):
    def manager(self, directory: str) -> MonitorManager:
        config = Path(directory) / "config.json"
        config.write_text(json.dumps({"database": str(Path(directory) / "s.db"), "capture_dir": directory, "streams": []}))
        manager = MonitorManager(config)
        self.addCleanup(manager.store.db.close)
        return manager

    def test_status_adds_channel_and_keeps_it_in_lite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self.manager(directory)
            run = Run(self)
            run.play(12)
            manager.settings["streams"] = [{"id": "a", "name": "A", "url": "udp://239.0.0.1:1"},
                                           {"id": "b", "name": "B", "url": "udp://239.0.0.2:1", "enabled": False}]
            manager.workers["a"] = SimpleNamespace(state=run.worker.state, stop_event=run.worker.stop_event)
            for lite in (False, True):
                first, second = manager.status(lite=lite)["streams"]
                self.assertEqual((first["channel"]["state"], first["channel"]["basis"]), ("ok", "flags"))
                self.assertEqual(second["channel"]["state"], "not_monitored")

    def test_idle_rows_carry_no_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self.manager(directory)
            state = {"status": "failed", "metrics": {}}
            manager.workers["a"] = SimpleNamespace(state=lambda: state, stop_event=SimpleNamespace(is_set=lambda: False))
            manager.idle_samples(1000.0)
            self.assertEqual(manager.idle_samples(1004.0), 1)
            self.assertEqual(manager.store.db.execute("SELECT ses_flags FROM metrics").fetchone()[0], NO_SIGNAL)


class FailedReceiverTests(unittest.TestCase):
    """A receiver that cannot start is restarted for ever; the channel must still become Down, not "not monitored"."""

    def supervisor(self, directory: str) -> ProcessWorker:
        return ProcessWorker(StreamConfig("a", "A", "udp://239.0.0.1:1"), Recorder(), Path(directory), {}, lambda path: 1)

    def test_restarts_of_a_failing_input_stay_failed_and_reach_down(self) -> None:
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, mock.patch("streamscope.receiver.time", clock):
            supervisor = self.supervisor(directory)
            supervisor._event("state", ({"status": "failed", "error": "no such interface", "snapshot_at": clock.now},), {})
            for second in range(20):
                clock.now += 1.0
                if second % 4 == 0:             # the supervisor restarts it: a new child reports "starting"
                    supervisor.snapshot = {"status": "restarting", "metrics": {}}
                supervisor._tick_failed()
            state = supervisor.state()
            self.assertEqual((state["status"], state["error"]), ("failed", "no such interface"))
            channel = channel_status.derive(state, clock.now)
            self.assertEqual((channel["state"], channel["cause"]), ("down", "NO_SIGNAL"))

            supervisor._event("state", ({"status": "running", "snapshot_at": clock.now},), {})
            self.assertEqual(supervisor.state()["status"], "running")
            self.assertNotIn("service", supervisor.state())

    def test_a_crash_is_still_restarting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self.supervisor(directory)
            supervisor.snapshot = {"status": "restarting", "metrics": {}}
            supervisor._tick_failed()
            self.assertEqual(supervisor.state()["status"], "restarting")


if __name__ == "__main__":
    unittest.main()
