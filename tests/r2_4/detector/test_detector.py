"""Black, frozen and silent checks (2.4.0 package 4B): settings, judgement, and runs with a real FFmpeg on synthetic streams."""
from __future__ import annotations

import datetime
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from streamscope import channel_settings as cs, content_check as cc


def settings(**kw):
    return cc.worker_settings({"v": 1, "enabled": True, **kw}, "UTC")


INFO = {"signal": True, "tables": True, "programs": 1, "encrypted": False, "video": True, "audio": True, "signature": ((256, 27),)}


class SettingsTest(unittest.TestCase):
    def test_defaults_and_refusals(self):
        self.assertEqual(cc.clean({"enabled": True}), {"v": 1, "enabled": True, "black_s": 10, "frozen_s": 10, "silent_s": 10, "quiet": []})
        self.assertFalse(cc.settings_of(None)["enabled"])
        good = {"checks": ["silent"], "days": [1, 7], "from": "23:00", "to": "01:00"}
        self.assertEqual(cc.clean({"quiet": [good]})["quiet"], [good])
        for bad in ({"black_s": 4}, {"black_s": 3601}, {"black_s": 10.0}, {"enabled": "yes"}, {"x": 1},
                    {"enabled": True, "black_s": 0, "frozen_s": 0, "silent_s": 0}, {"quiet": [{**good, "to": "23:00"}]},
                    {"quiet": [{**good, "days": [0]}]}, {"quiet": [{**good, "from": "24:00"}]}, {"quiet": [{**good, "checks": []}]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                cc.clean(bad)

    def test_channel_settings_validates_content(self):
        merged = cs.merge(cs.empty(), {"content": {"v": 1, "enabled": True, "black_s": 0}})
        self.assertEqual((merged["content"]["black_s"], merged["content"]["frozen_s"]), (0, 10))
        with self.assertRaises(ValueError):
            cs.merge(cs.empty(), {"content": {"enabled": True, "silent_s": 1}})
        self.assertIsNone(cs.merge(cs.empty(), {"content": None})["content"])

    def test_quiet_past_midnight(self):
        quiet = [{"checks": ["silent"], "days": [1], "from": "23:00", "to": "01:00"}]          # Monday
        at = lambda day, hour: datetime.datetime(2026, 1, day, hour, 30, tzinfo=ZoneInfo("UTC"))   # 5 January 2026 is a Monday
        self.assertTrue(cc.quiet_now(quiet, "silent", at(5, 23)))
        self.assertTrue(cc.quiet_now(quiet, "silent", at(6, 0)))
        self.assertFalse(cc.quiet_now(quiet, "silent", at(5, 0)))
        self.assertFalse(cc.quiet_now(quiet, "silent", at(6, 23)))
        self.assertFalse(cc.quiet_now(quiet, "black", at(5, 23)))

    def test_limit_keeps_the_checked_channels(self):
        self.assertEqual(cc.admit(list("abcde"), set(), 4), set("abcd"))
        self.assertEqual(cc.admit(list("abcde"), {"e"}, 4), set("eabc"))

    def test_command_is_the_measured_one(self):
        args = cc.command({"black_s": 10, "frozen_s": 10}, 10)
        text = " ".join(args)
        for part in ("-threads 1", "-skip_frame:v nokey -i pipe:0", "-filter_threads 1",
                     "scale=320:-2:flags=fast_bilinear,blackdetect=d=10:pix_th=0.10,freezedetect=n=-50dB:d=10,metadata=mode=print",
                     "-map 0:a? -af silencedetect=n=-60dB:d=10"):
            self.assertIn(part, text)
        self.assertNotIn("skip_frame", " ".join(cc.command(None, 10)))
        self.assertNotIn("silencedetect", " ".join(cc.command({"black_s": 10, "frozen_s": 0}, 0)))


class JudgeTest(unittest.TestCase):
    """The judgement with a stand-in process and a clock of its own; what FFmpeg "said" is put into the run."""

    def setUp(self):
        self.now = 1_000_000.0
        self.detectors = []

    def tearDown(self):
        for detector in self.detectors:
            detector.close()

    def detector(self, **kw):
        detector = cc.Detector(settings(**kw), clock=lambda: self.now, build=lambda video, silent: ["cat"])
        self.detectors.append(detector)
        return detector

    def started(self, detector, info=INFO):
        detector.judge(info)
        deadline = time.time() + 5
        while (detector.run is None or detector.run.key != detector.wanted) and time.time() < deadline:
            time.sleep(0.01)
        run = detector.run
        run.frames, run.tracks = 100, 1
        return run

    def advance(self, detector, seconds, info=INFO):
        alarms = []
        for _ in range(seconds):
            self.now += 1
            detector.run.picture_at = [self.now - 2, self.now - 1, self.now]
            alarms = detector.judge(info)
        return alarms

    def test_ok_only_after_warming_up(self):
        detector = self.detector()
        self.started(detector)
        self.advance(detector, 5)
        self.assertEqual((detector.state["state"], detector.state["reason"]), ("unavailable", cc.STARTING))
        self.advance(detector, 11)
        self.assertEqual(detector.state["state"], "ok")

    def test_black_hides_frozen_and_needs_its_duration(self):
        detector = self.detector()
        run = self.started(detector)
        self.advance(detector, 20)
        run.black_from, run.frozen_from = self.now, self.now - 10
        self.advance(detector, 9)
        self.assertIsNone(detector.state["black_since"])
        alarms = self.advance(detector, 1)
        self.assertEqual(detector.state["state"], "fault")
        self.assertIsNotNone(detector.state["black_since"])
        self.assertIsNone(detector.state["frozen_since"])
        self.assertEqual([a[0] for a in alarms], ["BLACK_PICTURE"])
        run.black_from = run.frozen_from = None
        self.assertEqual(self.advance(detector, 1), [])
        self.assertEqual(detector.state["state"], "ok")

    def test_silent_only_when_every_track_is(self):
        detector = self.detector()
        run = self.started(detector)
        run.tracks, run.silent = 2, {"a": self.now}
        self.advance(detector, 30)
        self.assertEqual(detector.state["state"], "ok")
        run.silent["b"] = self.now
        self.advance(detector, 10)
        self.assertIsNotNone(detector.state["silent_since"])

    def test_quiet_time_holds_and_the_duration_starts_after_it(self):
        start = datetime.datetime.fromtimestamp(self.now, ZoneInfo("UTC"))
        end = start + datetime.timedelta(minutes=2)
        detector = self.detector(quiet=[{"checks": ["silent"], "days": [1, 2, 3, 4, 5, 6, 7], "from": start.strftime("%H:%M"),
                                         "to": end.strftime("%H:%M")}])
        run = self.started(detector)
        run.silent = {"a": self.now}
        while datetime.datetime.fromtimestamp(self.now + 1, ZoneInfo("UTC")).strftime("%H:%M") < end.strftime("%H:%M"):
            self.advance(detector, 1)
            self.assertIsNone(detector.state["silent_since"])
        self.advance(detector, 9)
        self.assertIsNone(detector.state["silent_since"])
        self.advance(detector, 2)
        self.assertEqual(detector.state["state"], "fault")

    def test_cases_that_cannot_be_checked(self):
        for change, text in (({"encrypted": True}, "encrypted"), ({"programs": 2}, "more than one program"),
                             ({"tables": False}, "tables"), ({"video": False}, "no picture stream"),
                             ({"audio": False}, "no sound track"), ({"signal": False}, cc.NO_SIGNAL)):
            detector = self.detector()
            detector.judge({**INFO, **change})
            self.assertEqual(detector.state["state"], "unavailable", change)
            if text not in ("no picture stream", "no sound track"):
                self.assertIn(text, detector.state["reason"])

    def test_too_few_key_frames(self):
        detector = self.detector()
        run = self.started(detector)
        self.advance(detector, 20)
        run.black_from = self.now - 60
        for _ in range(12):                              # no new picture
            self.now += 1
            detector.judge(INFO)
        self.assertEqual(detector.state["state"], "unavailable")
        self.assertIn("key frames", detector.state["reason"])

    def test_unavailable_alarm_only_when_it_lasts(self):
        detector = self.detector()
        info = {**INFO, "encrypted": True}
        self.assertEqual(detector.judge(info), [])
        self.now += 59
        self.assertEqual(detector.judge(info), [])
        self.now += 2
        self.assertEqual([a[0] for a in detector.judge(info)], ["CONTENT_CHECK_UNAVAILABLE"])
        detector.judge({**INFO, "signal": False})
        self.assertEqual(detector.judge(info), [])

    def test_a_dead_process_is_started_again_with_back_off(self):
        detector = self.detector()
        run = self.started(detector)
        run.process.kill()
        deadline = time.time() + 5
        while detector.crashes == 0 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(detector.crashes, 1)
        detector.judge(INFO)
        self.assertEqual(detector.state["reason"], cc.CRASHED)
        self.now += 3
        while (detector.run is None or detector.run is run) and time.time() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(detector.run)

    def test_a_stuck_process_never_delays_the_caller(self):
        detector = cc.Detector(settings(), clock=lambda: self.now, build=lambda video, silent: ["sleep", "60"])
        self.detectors.append(detector)
        detector.judge(INFO)
        deadline = time.time() + 5
        while detector.run is None and time.time() < deadline:
            time.sleep(0.01)
        began = time.monotonic()
        for _ in range(20_000):
            detector.feed(b"\x47" + bytes(1315))
        self.assertLess(time.monotonic() - began, 2)
        self.assertLessEqual(detector.queued, cc.QUEUE_BYTES)
        detector.judge(INFO)
        self.assertEqual(detector.state["reason"], cc.LAGGING)
        began = time.monotonic()
        process = detector.run.process
        detector.close()
        self.assertLess(time.monotonic() - began, 3)
        self.assertIsNotNone(process.poll())

    def test_off_and_over_the_limit(self):
        detector = cc.Detector(cc.worker_settings(None, "UTC"), build=lambda v, s: ["cat"])
        detector.judge(INFO)
        detector.feed(b"x")
        self.assertEqual((detector.state["state"], detector.queued, detector.thread), ("off", 0, None))
        detector.configure(cc.worker_settings({"enabled": True}, "UTC", cc.limit_reason(4)))
        detector.judge(INFO)
        self.assertEqual(detector.state["state"], "unavailable")
        self.assertIn("at most 4", detector.state["reason"])


class SingleApplicationTest(unittest.TestCase):
    def test_limit_zone_and_saved_settings_reach_the_receivers(self):
        from types import SimpleNamespace

        from streamscope.monitor import MonitorManager

        saved = {name: {"v": 1, "enabled": True} for name in ("a", "b", "c")}
        workers = {name: SimpleNamespace(settings={}) for name in ("a", "b", "c", "d")}
        for worker in workers.values():
            worker.set_content = lambda value, w=worker: w.settings.update(content=value)
        manager = SimpleNamespace(settings={"streams": [{"id": n} for n in "abcd"], "content_check_limit": 2, "timezone": "Europe/Paris"},
                                  workers=workers, _saved_settings=lambda key: saved)
        manager._content_settings = lambda: MonitorManager._content_settings(manager)
        MonitorManager.apply_content_settings(manager)
        got = {name: worker.settings["content"] for name, worker in workers.items()}
        self.assertEqual([got[n]["blocked"] for n in "abcd"], [None, None, cc.limit_reason(2), None])
        self.assertEqual((got["a"]["tz"], got["d"]["enabled"]), ("Europe/Paris", False))
        del saved["a"]                                  # switched off: the waiting channel gets its place
        MonitorManager.apply_content_settings(manager)
        self.assertEqual([workers[n].settings["content"]["blocked"] for n in "bc"], [None, None])


FFMPEG = shutil.which("ffmpeg")
FILTERS = subprocess.run([FFMPEG, "-hide_banner", "-filters"], capture_output=True, text=True).stdout if FFMPEG else ""
SECONDS = 24


def sample(directory: Path, name: str) -> Path:
    moving, tone = "testsrc2=size=640x360:rate=25", "sine=frequency=500:sample_rate=48000"
    video = {"black": "color=c=black:size=640x360:rate=25", "frozen": "smptebars=size=640x360:rate=25"}.get(name, moving)
    audio = "anullsrc=r=48000:cl=mono" if name == "silent" else tone
    path = directory / f"{name}.ts"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", video, "-f", "lavfi", "-i", audio,
                    "-t", str(SECONDS), "-c:v", "mpeg2video", "-g", "25", "-b:v", "2M", "-c:a", "mp2", "-muxrate", "3M",
                    "-f", "mpegts", str(path)], check=True)
    return path


@unittest.skipUnless("blackdetect" in FILTERS and "freezedetect" in FILTERS, "FFmpeg with the detect filters is not installed")
class FfmpegTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.samples = {n: sample(Path(cls.directory.name), n) for n in ("normal", "black", "frozen", "silent")}

    def test_each_fault_is_found_and_normal_is_ok(self):
        detectors = {n: cc.Detector(settings(black_s=5, frozen_s=5, silent_s=5)) for n in self.samples}
        for detector in detectors.values():
            self.addCleanup(detector.close)
        data = {n: p.read_bytes() for n, p in self.samples.items()}
        states, alarms = {}, {n: set() for n in data}
        step = 0.1
        began = time.monotonic()
        for tick in range(int(SECONDS / step)):
            for name, detector in detectors.items():
                size = len(data[name]) // int(SECONDS / step) // 188 * 188
                for at in range(tick * size, (tick + 1) * size, 1316):
                    detector.feed(data[name][at:min(at + 1316, (tick + 1) * size)])
                if tick % 10 == 9:
                    alarms[name] |= {a[0] for a in detector.judge(INFO)}
                    states[name] = detector.snapshot()
            time.sleep(max(0.0, began + (tick + 1) * step - time.monotonic()))
        self.assertEqual(states["normal"]["state"], "ok", states["normal"])
        self.assertEqual(alarms["normal"], set())
        for name, code, key in (("black", "BLACK_PICTURE", "black_since"), ("frozen", "FROZEN_PICTURE", "frozen_since"),
                                ("silent", "SILENT_AUDIO", "silent_since")):
            self.assertEqual(states[name]["state"], "fault", (name, states[name]))
            self.assertEqual(alarms[name], {code}, name)
            self.assertIsNotNone(states[name][key])
        processes = [d.run.process for d in detectors.values()]
        for detector in detectors.values():
            detector.close()
        self.assertTrue(all(p.poll() is not None for p in processes))

    @unittest.skipUnless(os.name == "posix", "process groups")
    def test_in_the_receiver(self):
        """A real receiver process over UDP: the fault is reported; killing FFmpeg changes nothing in the receiver."""
        import psutil

        from streamscope import monitor, receiver

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        class Records:
            alarms: list = []

            def alarm(self, stream_id, priority, code, message, **kw):
                self.alarms.append(code)

            def __getattr__(self, name):
                return lambda *a, **k: None

        data = self.samples["black"].read_bytes()
        stop = threading.Event()

        def send():
            out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            pause = SECONDS / (len(data) / 1316)
            while not stop.is_set():
                began = time.monotonic()
                for index, at in enumerate(range(0, len(data), 1316)):
                    if stop.is_set():
                        break
                    out.sendto(data[at:at + 1316], ("127.0.0.1", port))
                    time.sleep(max(0.0, began + index * pause - time.monotonic()))
            out.close()

        config = monitor.StreamConfig(id="t", name="t", url=f"udp://127.0.0.1:{port}")
        worker = receiver.ProcessWorker(config, Records(), Path(self.directory.name), {}, None)
        worker.set_content(settings(black_s=5, frozen_s=5, silent_s=0))
        worker.start()
        sender = threading.Thread(target=send, daemon=True)
        sender.start()

        def wait(test, seconds):
            deadline = time.time() + seconds
            while time.time() < deadline:
                state = worker.state()
                if test(state):
                    return state
                time.sleep(0.2)
            self.fail(f"timed out: {worker.state().get('content')}")

        try:
            state = wait(lambda s: s.get("content", {}).get("state") == "fault", 45)
            self.assertIsNotNone(state["content"]["black_since"])
            self.assertIn("BLACK_PICTURE", Records.alarms)
            child = psutil.Process(state["receiver_pid"])
            ffmpeg = [p for p in child.children() if p.name() == "ffmpeg"]
            self.assertEqual(len(ffmpeg), 1)
            self.assertEqual(os.getpgid(ffmpeg[0].pid), child.pid)
            packets = state["metrics"]["packets"]
            os.kill(ffmpeg[0].pid, signal.SIGKILL)
            after = wait(lambda s: s["metrics"]["packets"] > packets + 1000 and any(
                p.name() == "ffmpeg" and p.pid != ffmpeg[0].pid for p in child.children()), 20)
            self.assertEqual((after["status"], after["receiver_restarts"]), ("running", 0))
            worker.set_content(cc.worker_settings(None, "UTC"))
            wait(lambda s: s["content"]["state"] == "off" and not child.children(), 15)
            worker.set_content(settings(black_s=5))
            wait(lambda s: child.children(), 15)
            left = child.children()
        finally:
            stop.set()
            worker.stop()
            worker.join(timeout=15)
        gone, alive = psutil.wait_procs(left, timeout=5)
        self.assertEqual(alive, [], "FFmpeg outlived its receiver")


if __name__ == "__main__":
    unittest.main()
