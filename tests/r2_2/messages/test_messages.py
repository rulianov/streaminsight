"""2.2.0 messages: Down from the channel status, readable name and sentence first, code in small print, first step and role."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from streamscope import alarm_catalog
from streamscope import service_state as S
from streamscope.notify import Notifier, _pid_variant, render

SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
spec = importlib.util.spec_from_file_location("make_fixtures", Path(__file__).resolve().parents[1] / "fixtures" / "make_fixtures.py")
make = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make)
T0 = make.T0


class Harness:
    def __init__(self, directory, **rule):
        self.now = T0
        self.streams = []
        self.sent = []
        self.tracker = S.ServiceTracker()
        self.notifier = Notifier(Path(directory) / "n.json", lambda: self.streams, send=self.send, clock=lambda: self.now, threaded=False)
        self.notifier.save({"enabled": True, "group_window_s": 0, "max_per_minute": 60,
                            "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
                            "rules": [{"name": "Ops", "channels": ["aaaaaaaa"], "repeat_window_s": 0, "health": False,
                                       "alarms": False, "input_state": True, **rule}]})
        self.notifier.started = T0 - 100

    def send(self, url, payload):
        self.sent.append(payload)
        return "ok"

    def run(self, seconds, flags, tracks=None, status="running", packets=True):
        """``seconds`` one-second samples; the detector looks every second."""
        for _ in range(seconds):
            self.now += 1
            self.tracker.update(self.now, flags, tracks)
            self.streams[:] = [{"id": "a", "name": "Channel A", "status": status, "enabled": True,
                                "last_packet_at": self.now if packets else T0, "service": self.tracker.snapshot()}]
            self.notifier.tick()

    def bodies(self):
        return [p["attachments"][0]["blocks"][0]["text"]["text"] for p in self.sent]

    def small(self):
        return [p["attachments"][0]["blocks"][1]["elements"][0]["text"] for p in self.sent]


class Down(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.h = Harness(self.dir.name)

    def test_no_sound_while_packets_arrive(self):
        self.h.run(30, 0)
        self.h.run(14, S.NO_AUDIO)
        self.assertEqual(self.h.sent, [])
        self.h.run(2, S.NO_AUDIO)
        self.assertEqual(len(self.h.sent), 1)
        self.assertEqual(self.h.bodies()[0], "*🔴 Channel A — Input down*\nNo sound for 15 s.\n"
                         "First step: Check the source that feeds the encoder. Tell: Encoder team.")
        self.assertIn("PID_ERROR", self.h.small()[0])
        self.h.run(60, S.NO_AUDIO)
        self.assertEqual(len(self.h.sent), 1)
        self.h.run(9, 0)
        self.assertEqual(len(self.h.sent), 1)
        self.h.run(2, 0)
        self.assertEqual(self.h.bodies()[1], "*✅ Channel A — Input restored*\nPicture and sound are arriving. Down for 76 s")

    def test_short_outage_and_degraded_send_nothing(self):
        self.h.run(30, 0)
        self.h.run(12, S.NO_VIDEO)      # Down, but shorter than input_down_after_s, then recovering
        self.h.run(30, 0)
        self.h.run(60, S.PARTIAL)
        self.assertEqual(self.h.sent, [])

    def test_restarted_receiver_does_not_report_restored_too_early(self):
        self.h.run(30, 0)
        self.h.run(20, S.NO_AUDIO)
        self.h.tracker = S.ServiceTracker()
        self.h.run(40, S.NO_AUDIO)
        self.assertEqual(len(self.h.sent), 1)

    def test_stale_state_uses_the_old_rule(self):
        self.h.run(30, 0)
        for _ in range(20):
            self.h.now += 1
            self.h.streams[0]["status"] = "unresponsive"
            self.h.notifier.tick()
        self.assertIn("Receiver unresponsive\nFirst step:", self.h.bodies()[0])
        self.assertIn("Tell: StreamInsight administrator.", self.h.bodies()[0])

    def test_failed_input_keeps_its_error_as_small_print(self):
        self.h.run(20, S.NO_SIGNAL, status="failed", packets=False)
        self.h.streams[0]["error"] = "address already in use"
        self.h.run(1, S.NO_SIGNAL, status="failed", packets=False)
        self.assertEqual(len(self.h.sent), 1)
        self.assertIn("No signal for ", self.h.bodies()[0])
        self.assertIn("INPUT_FAILED", self.h.small()[0])

    def test_docker_streams_items_have_service_but_no_channel(self):
        """``MonitorManager.streams()`` (what the notifier reads) has no ``channel`` key; only ``status()`` adds it."""
        def look(flags, seconds, age=0.0):
            for _ in range(seconds):
                self.h.now += 1
                self.h.tracker.update(self.h.now, flags)
                self.h.streams[:] = [{"id": "a", "name": "Channel A", "status": "running", "enabled": True, "last_packet_at": self.h.now,
                                      "snapshot_at": self.h.now - age, "snapshot_age_s": age, "service": self.h.tracker.snapshot()}]
                self.h.notifier.tick()
        look(0, 30)
        look(S.NO_VIDEO, 20, age=11)        # a stale state says nothing about the channel: packets are fresh, so nothing is sent
        self.assertEqual(self.h.sent, [])
        look(S.NO_VIDEO, 2, age=0.2)
        self.assertIn("No picture for ", self.h.bodies()[0])
        self.assertNotIn("channel", self.h.streams[0])

    def test_older_probe_keeps_the_old_rule(self):
        for _ in range(40):
            self.h.now += 1
            self.h.streams[:] = [{"id": "a", "name": "Channel A", "status": "running", "enabled": True, "last_packet_at": T0}]
            self.h.notifier.tick()
        self.assertIn("Input down*\nNo packets for 15 s\nFirst step:", self.h.bodies()[0])
        self.assertIn("NO_SIGNAL", self.h.small()[0])


class Alarms(unittest.TestCase):
    def send(self, code, message, pid=257):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d, alarms=True, priorities=[1, 2, 3], input_state=False)
            h.notifier.submit("alarm", {"ts": h.now, "stream_id": "a", "priority": 1, "code": code, "message": message, "pid": pid})
            h.notifier.tick()
            return h.bodies()[0], h.small()[0]

    def test_readable_name_sentence_advice_and_code_in_small_print(self):
        message = "No packets for 1.2 s on PID 257 (0x0101) AAC (ADTS), which the PMT references (TR 101 290 1.6; limit 1 s for video and audio)"
        body, small = self.send("PID_ERROR", message)
        self.assertEqual(body.splitlines()[0], "*🔴 a — Sound missing*")
        self.assertEqual(body.splitlines()[1], alarm_catalog.entry("PID_ERROR")["plain"])
        self.assertEqual(body.splitlines()[2], "First step: Check the source that feeds the encoder. Tell: Encoder team.")
        self.assertNotIn("PID_ERROR", body)
        self.assertIn(message, small)
        self.assertIn("TR 101 290 P1 · 1.6 PID error · PID_ERROR", small)

    def test_unknown_code_keeps_code_and_message(self):
        body, small = self.send("SOMETHING_NEW", "as before")
        self.assertEqual(body, "*🔴 a — SOMETHING_NEW*\nas before")
        self.assertIn("Other alarm · SOMETHING_NEW", small)

    def test_variant(self):
        self.assertEqual(_pid_variant("on PID 256 (0x0100) H.264/AVC video, which"), "video")
        self.assertEqual(_pid_variant("on PID 257 (0x0101) AC-3 audio (ATSC), which"), "audio")
        self.assertIsNone(_pid_variant("on PID 258 (0x0102), which the PMT references; limit 1 s for video and audio"))

    def test_every_type_has_a_readable_label_on_the_page(self):
        with tempfile.TemporaryDirectory() as d:
            rows = Harness(d).notifier.public()["catalog"]["alarms"]
        self.assertEqual({r["code"]: r["label"] for r in rows}["CC_ERROR"], "Packets missing or out of order")

    def test_grouped_lines_name_whom_to_tell(self):
        item = {"severity": "critical", "subject": "A", "title": "No signal", "text": "x", "action": "First step: y", "tell": "Sender of the stream",
                "detail": "z", "meta": [], "ts": T0, "link": ""}
        _url, payload = render({"type": "slack", "url": SLACK}, [item, {**item, "subject": "B"}], {})
        self.assertIn("🔴 A — No signal (tell: Sender of the stream)", json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
