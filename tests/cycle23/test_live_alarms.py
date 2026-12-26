"""Cycle 23 W2: live PID_error (A5), alarm codes vs notification rules (A6), repeat aggregation and the active alarm
state (A10). A real `StreamWorker` (thread not started) is fed synthetic TS with virtual arrival times; its 1 s tick
(`_check_alarms`) is driven by hand with `time.time` patched."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from streamscope.monitor import ACTIVE_CLEAR_S, MonitorManager, StreamConfig, StreamWorker
from streamscope.notify import ALARMS, Notifier

from .synth import AUDIO, SUBS, VIDEO, Mux

BASE = 1_800_000_000.0
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"


class FakeStore:
    dropped = 0

    def __init__(self):
        self.alarms = []

    def alarm(self, stream_id, priority, code, message, pid=None, value=None):
        self.alarms.append({"stream_id": stream_id, "priority": priority, "code": code, "message": message, "pid": pid,
                            "value": value, "ts": self.now})

    def metric(self, *a, **k):
        pass

    def scte35(self, *a, **k):
        pass

    def pid_metrics(self, *a, **k):
        pass


class Clock:
    def __init__(self):
        self.t = BASE

    def __call__(self):
        return self.t


class Rig:
    def __init__(self, tmp, **config):
        self.clock = Clock()
        self.store = FakeStore()
        self.store.now = BASE
        self.patch = mock.patch("time.time", self.clock)
        self.patch.start()
        cfg = StreamConfig(id="t1", name="T1", url="udp://239.1.1.1:5000", **config)
        self.worker = StreamWorker(cfg, self.store, Path(tmp))
        self.previous = self.worker.analyzer.snapshot()

    def close(self):
        self.patch.stop()

    def set(self, t):
        self.clock.t = BASE + t
        self.store.now = self.clock.t

    def run(self, mux: Mux, tick: float = 1.0, until: float | None = None):
        """Feed the mux as 7-packet datagrams at their virtual times and tick every `tick` seconds."""
        next_tick, batch, stamp = tick, [], None
        for t, packet in mux.packets():
            while t >= next_tick:
                self._flush(batch, stamp)
                batch = []
                self.tick(next_tick)
                next_tick += tick
            if batch and (t != stamp or len(batch) == 7):
                self._flush(batch, stamp)
                batch = []
            batch.append(packet)
            stamp = t
        self._flush(batch, stamp)
        end = until if until is not None else mux.seconds
        while next_tick <= end:
            self.tick(next_tick)
            next_tick += tick

    def _flush(self, batch, stamp):
        if batch:
            self.set(stamp)
            self.worker.last_packet_at = BASE + stamp
            self.worker.analyzer.feed_datagram(b"".join(batch), BASE + stamp)

    def tick(self, t):
        self.set(t)
        current = self.worker.analyzer.snapshot()
        self.worker._check_alarms(self.previous, current)
        self.previous = current

    def codes(self, code=None):
        return [(a["code"], a["pid"]) for a in self.store.alarms if code is None or a["code"] == code]


class LivePidError(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rig = Rig(self.tmp.name)

    def tearDown(self):
        self.rig.close()
        self.tmp.cleanup()

    def test_audio_pid_silent_for_1_5_s_raises_one_pid_error_and_clears(self):
        for offset in (0.2, 0.5, 0.9):  # wherever the gap falls between two ticks
            with self.subTest(offset=offset):
                rig = Rig(self.tmp.name)
                try:
                    rig.run(Mux(seconds=8, data_period=3.0, stop_pids={AUDIO: (3 + offset, 4.5 + offset)}))
                    self.assertEqual(rig.codes("PID_ERROR"), [("PID_ERROR", AUDIO)])
                    alarm = next(a for a in rig.store.alarms if a["code"] == "PID_ERROR")
                    self.assertEqual(alarm["priority"], 1)
                    self.assertGreater(alarm["value"], 1.0)
                    self.assertIn("PID 257 (0x0101)", alarm["message"])
                    self.assertEqual(rig.worker.pid_missing, {})          # cleared once packets came back
                    self.assertEqual(rig.worker.state()["pid_missing"], {})
                finally:
                    rig.close()

    def test_sporadic_data_pids_and_short_gaps_raise_nothing(self):
        self.rig.run(Mux(seconds=8, data_period=4.0, stop_pids={AUDIO: (3.0, 3.8)}))
        self.assertEqual(self.rig.codes("PID_ERROR"), [])
        self.assertEqual(self.rig.codes("PTS_ERROR"), [("PTS_ERROR", AUDIO)])  # 800 ms > 700 ms: the TR check still fires
        self.assertNotIn(SUBS, [pid for _, pid in self.rig.codes()])

    def test_pid_that_stays_away_is_reported_every_tick_and_becomes_active(self):
        self.rig.run(Mux(seconds=8, stop_pids={AUDIO: (2.0, 99)}))
        self.assertEqual(self.rig.codes("PID_ERROR"), [("PID_ERROR", AUDIO)])  # one event in the 10 s window
        self.assertIn(AUDIO, self.rig.worker.pid_missing)
        active = self.rig.worker.state()["active_alarms"]
        self.assertIn(("PID_ERROR", AUDIO), [(a["code"], a["pid"]) for a in active])

    def test_whole_ts_silence_is_no_signal_not_pid_error(self):
        mux = Mux(seconds=10, stop_pids={pid: (3.0, 7.0) for pid in (VIDEO, AUDIO)})
        # nothing at all is sent while video and audio are away, except PSI: drop PSI too by feeding only outside the gap
        packets = [(t, p) for t, p in mux.packets() if not 3.0 <= t < 7.0]
        mux.packets = lambda: iter(packets)
        self.rig.run(mux)
        self.assertEqual(self.rig.codes("PID_ERROR"), [])
        self.assertIn("NO_SIGNAL", [c for c, _ in self.rig.codes()])


class Aggregation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rig = Rig(self.tmp.name)
        self.worker = self.rig.worker

    def tearDown(self):
        self.rig.close()
        self.tmp.cleanup()

    def alarm(self, t, value, code="PACKET_LOSS"):
        self.rig.set(t)
        self.worker._alarm(1, code, f"{value} TS packets lost in the last second", value=value)

    def test_repeats_inside_the_window_add_up_in_the_next_event(self):
        for t in range(0, 5):
            self.alarm(t, 5)
        self.alarm(10, 7)
        events = self.rig.store.alarms
        self.assertEqual([e["value"] for e in events], [5, 27])
        self.assertIn("+4 repeat(s) since the previous alarm 10 s ago; 27 in total", events[1]["message"])

    def test_repeats_that_stop_are_flushed_when_the_window_ends(self):
        self.alarm(0, 3)
        self.alarm(1, 4)
        self.alarm(2, 5)
        self.rig.set(9.5)
        self.worker._flush_suppressed(BASE + 9.5)
        self.assertEqual(len(self.rig.store.alarms), 1)
        self.worker._flush_suppressed(BASE + 10.0)
        events = self.rig.store.alarms
        self.assertEqual([e["value"] for e in events], [3, 9])
        self.assertIn("2 repeat(s) over 1 s after the previous alarm; 9 in total", events[1]["message"])
        self.worker._flush_suppressed(BASE + 30.0)
        self.assertEqual(len(self.rig.store.alarms), 2)

    def test_level_alarms_keep_their_value_and_count_repeats(self):
        self.alarm(0, 80, code="MDI_DELAY_FACTOR")
        self.alarm(3, 90, code="MDI_DELAY_FACTOR")
        self.alarm(12, 70, code="MDI_DELAY_FACTOR")
        self.assertEqual([e["value"] for e in self.rig.store.alarms], [80, 70])
        self.assertTrue(self.rig.store.alarms[1]["message"].endswith("(+1 repeat(s) since the previous alarm 12 s ago)"))


class ActiveState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rig = Rig(self.tmp.name)
        self.worker = self.rig.worker

    def tearDown(self):
        self.rig.close()
        self.tmp.cleanup()

    def report(self, t, code="NO_SIGNAL", pid=None):
        self.rig.set(t)
        self.worker._alarm(1, code, "No input packets for more than 2.5 seconds", pid=pid)

    def active(self, t):
        return [(a["code"], a["pid"]) for a in self.worker.active_alarms(BASE + t)]

    def test_raised_after_2_s_and_cleared_after_10_s_clean(self):
        self.report(0)
        self.report(1)
        self.assertEqual(self.active(1), [])
        self.report(2)
        self.assertEqual(self.active(2), [("NO_SIGNAL", None)])
        row = self.worker.active_alarms(BASE + 2)[0]
        self.assertEqual((row["since"], row["raised_at"], row["reports"]), (BASE, BASE + 2, 3))
        self.assertEqual(self.active(2 + ACTIVE_CLEAR_S - 0.1), [("NO_SIGNAL", None)])
        self.assertEqual(self.active(2 + ACTIVE_CLEAR_S), [])
        self.worker._expire_conditions(BASE + 12)
        self.assertEqual(self.worker.conditions, {})

    def test_a_single_burst_is_not_raised_and_gaps_under_10_s_keep_the_episode(self):
        self.report(0, "CC_ERROR", 256)
        self.assertEqual(self.active(0.5), [])
        self.report(6, "CC_ERROR", 256)  # still the same episode (6 s < 10 s clean), now 6 s long
        self.assertEqual(self.active(6), [("CC_ERROR", 256)])
        self.report(30, "CC_ERROR", 256)  # new episode after a clean 24 s
        self.assertEqual(self.active(30), [])

    def test_state_exposes_active_alarms_sorted_by_priority(self):
        for t in (0, 1, 2):
            self.rig.set(t)
            self.worker._alarm(3, "BITRATE", "bitrate", value=1)
            self.worker._alarm(1, "PID_ERROR", "pid", value=1.5, pid=257)
        state = self.worker.state()
        self.assertEqual([a["code"] for a in state["active_alarms"]], ["PID_ERROR", "BITRATE"])
        self.assertEqual(state["pid_unreferenced"], [])


class NotificationCodes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = BASE
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def notifier(self):
        return Notifier(Path(self.tmp.name) / "n.json", lambda: [], send=lambda url, payload: self.sent.append(payload) or "ok",
                        clock=lambda: self.now, threaded=False)

    @staticmethod
    def settings(codes):
        return {"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
                "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
                "rules": [{"name": "CC only", "channels": ["aaaaaaaa"], "priorities": [], "codes": codes,
                           "repeat_window_s": 0, "input_state": False, "health": False}]}

    def worker_cc_alarm(self):
        """A CC error produced by the analyzer and reported by a real StreamWorker tick."""
        rig = Rig(self.tmp.name)
        try:
            mux = Mux(seconds=2)
            packets = list(mux.packets())
            rig.set(0)
            rig.worker.analyzer.feed_datagram(b"".join(p for _, p in packets[:40]), BASE)
            rig.tick(1)
            rig.worker.analyzer.feed_datagram(mux.pkt(AUDIO, b"\x00", cc=(mux.cc[AUDIO] + 3) & 15), BASE + 1.2)
            rig.tick(2)
            return [a for a in rig.store.alarms if a["code"] == "CC_ERROR"]
        finally:
            rig.close()

    def test_catalogue_uses_the_stored_upper_case_codes(self):
        for code in ("CC_ERROR", "PAT_ERROR", "PMT_ERROR", "PID_ERROR", "PTS_ERROR", "TS_SYNC_LOSS", "UNREFERENCED_PID"):
            self.assertIn(code, ALARMS)
        self.assertFalse([c for c in ALARMS if c != c.upper()])

    def test_rule_with_cc_error_routes_a_real_worker_alarm(self):
        alarms = self.worker_cc_alarm()
        self.assertEqual(len(alarms), 1)
        self.assertEqual(alarms[0]["pid"], AUDIO)
        n = self.notifier()
        n.save(self.settings(["CC_ERROR"]))
        n.submit("alarm", alarms[0])
        n.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Packets missing or out of order", json.dumps(self.sent[0]))

    def test_saved_rule_with_mixed_case_code_is_migrated_and_matches(self):
        path = Path(self.tmp.name) / "n.json"
        path.write_text(json.dumps(self.settings(["CC_error", "PTS_error"])))
        n = self.notifier()
        self.assertEqual(n.load_error, "")
        self.assertEqual(n.settings["rules"][0]["codes"], ["CC_ERROR", "PTS_ERROR"])
        n.submit("alarm", {"ts": self.now, "stream_id": "t1", "priority": 1, "code": "CC_ERROR", "message": "CC",
                           "pid": 256, "value": 1})
        n.submit("alarm", {"ts": self.now, "stream_id": "t1", "priority": 2, "code": "PTS_error", "message": "old sender",
                           "pid": 257, "value": 1})
        n.tick()
        self.assertEqual(len(self.sent), 1)                 # one grouped message carrying both
        self.assertIn("Picture or sound timing gap", json.dumps(self.sent[0]))


class InputSettings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "config.json"
        root = Path(self.tmp.name)
        path.write_text(json.dumps({"capture_dir": str(root / "c"), "database": str(root / "t.db"), "streams": []}))
        self.manager = MonitorManager(path)

    def tearDown(self):
        self.manager.stop()
        self.manager.store.db.close()
        self.tmp.cleanup()

    def test_defaults_and_validation(self):
        base = {"id": "a", "name": "A", "url": "udp://239.1.1.1:5000"}
        config = self.manager.validate_stream(base)
        self.assertEqual((config.pcr_repetition_limit_ms, config.psi_profile), (40.0, "atsc"))
        config = self.manager.validate_stream({**base, "pcr_repetition_limit_ms": 100, "psi_profile": "dvb"})
        self.assertEqual((config.pcr_repetition_limit_ms, config.psi_profile), (100.0, "dvb"))
        for bad in ({"pcr_repetition_limit_ms": 60}, {"pcr_repetition_limit_ms": "40"}, {"pcr_repetition_limit_ms": True},
                    {"psi_profile": "isdb"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.manager.validate_stream({**base, **bad})

    def test_worker_applies_the_settings_to_its_analyzer(self):
        with mock.patch("time.time", lambda: BASE):
            w = StreamWorker(StreamConfig(id="a", name="A", url="udp://239.1.1.1:5000", pcr_repetition_limit_ms=100.0,
                                          psi_profile="dvb"), FakeStore(), Path(self.tmp.name))
        self.assertEqual((w.analyzer.pcr_repetition_limit_ms, w.analyzer.psi_profile), (100.0, "dvb"))
        state = w.state()
        self.assertEqual((state["pcr_repetition_limit_ms"], state["psi_profile"]), (100.0, "dvb"))
        broken = StreamWorker(StreamConfig(id="b", name="B", url="udp://239.1.1.1:5000", pcr_repetition_limit_ms=7,
                                           psi_profile="x"), FakeStore(), Path(self.tmp.name))
        self.assertEqual((broken.analyzer.pcr_repetition_limit_ms, broken.analyzer.psi_profile), (40.0, "atsc"))


if __name__ == "__main__":
    unittest.main()
