"""2.4.0 content messages of the Docker notifier: one per fault and one when it ends; mute and maintenance are respected."""
import tempfile
import unittest
from pathlib import Path

from streamscope import service_state as S
from streamscope.mutes import new_mute
from streamscope.notify import Notifier

SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
T0 = 1_798_000_000.0


class Harness:
    def __init__(self, directory, **rule):
        self.now, self.streams, self.sent = T0, [], []
        self.tracker = S.ServiceTracker()
        self.notifier = Notifier(Path(directory) / "n.json", lambda: self.streams, send=self.send, clock=lambda: self.now,
                                 threaded=False)
        self.notifier.save({"enabled": True, "group_window_s": 0, "max_per_minute": 60,
                            "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
                            "rules": [{"name": "Ops", "channels": ["aaaaaaaa"], "repeat_window_s": 0, "health": False,
                                       "alarms": False, "input_state": True, **rule}]})
        self.notifier.started = T0 - 100

    def send(self, url, payload):
        self.sent.append(payload)
        return "ok"

    def run(self, seconds, state="ok", flags=0, status="running", alarms=(), **content):
        for _ in range(seconds):
            self.now += 1
            self.tracker.update(self.now, flags)
            self.streams[:] = [{"id": "a", "name": "Channel A", "status": status, "enabled": True, "last_packet_at": self.now,
                                "service": self.tracker.snapshot(), "active_alarms": list(alarms),
                                "content": {"v": 1, "state": state, "black_since": None, "frozen_since": None,
                                            "silent_since": None, "reason": "", **content}}]
            self.notifier.tick()

    def bodies(self):
        return [p["attachments"][0]["blocks"][0]["text"]["text"] for p in self.sent]


class Messages(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def harness(self, **rule):
        h = Harness(self.dir.name, **rule)
        h.run(30)
        return h

    def test_one_message_per_fault_and_one_when_it_ends(self):
        h = self.harness()
        h.run(120, "fault", black_since=h.now - 10)
        self.assertEqual(len(h.sent), 1)
        self.assertIn("🔴 Channel A — Black picture", h.bodies()[0])
        self.assertIn("The picture is black for", h.bodies()[0])
        self.assertIn("First step:", h.bodies()[0])
        h.run(10)
        self.assertEqual(len(h.sent), 2)
        self.assertIn("✅ Channel A — Black picture — ended", h.bodies()[1])

    def test_the_stored_alarm_sends_nothing_more(self):
        h = self.harness(alarms=True, priorities=[1, 2, 3])
        h.notifier.submit("alarm", {"stream_id": "a", "code": "BLACK_PICTURE", "priority": 1, "message": "black", "ts": h.now})
        h.run(5)
        self.assertEqual(h.sent, [])

    def test_rule_without_input_state_or_matching_alarm_gets_nothing(self):
        h = self.harness(input_state=False, alarms=True, priorities=[3])
        h.run(30, "fault", silent_since=h.now)
        self.assertEqual(h.sent, [])

    def test_rule_selecting_the_code(self):
        h = self.harness(input_state=False, alarms=True, codes=["SILENT_AUDIO"])
        h.run(30, "fault", silent_since=h.now)
        self.assertEqual(len(h.sent), 1)

    def test_unknown_is_not_over(self):
        h = self.harness()
        h.run(20, "fault", silent_since=h.now)
        h.run(20, "unavailable")
        h.run(20, status="reconnecting")
        h.run(20, flags=S.NO_AUDIO)           # Input down: content cannot be judged
        self.assertEqual([b.split("\n")[0] for b in h.bodies()][1:], ["*🔴 Channel A — Input down*"])

    def test_switched_off_is_forgotten_without_a_message(self):
        h = self.harness()
        h.run(20, "fault", frozen_since=h.now)
        h.run(20, "off")
        h.run(20)
        self.assertEqual(len(h.sent), 1)
        h.run(20, "fault", frozen_since=h.now)
        self.assertEqual(len(h.sent), 2)

    def test_frozen_that_turns_black_is_not_reported_as_moving(self):
        h = self.harness()
        h.run(20, "fault", frozen_since=h.now)
        h.run(20, "fault", frozen_since=h.now - 20, black_since=h.now)
        self.assertEqual(len(h.sent), 2)
        self.assertNotIn("ended", h.bodies()[1])

    def test_changed_content_is_reported_once_with_the_differences(self):
        h = self.harness()
        h.run(60, "off", differences=[{"message": "language ger is missing"}])
        self.assertEqual(len(h.sent), 1)
        self.assertIn("The channel differs from what is expected: language ger is missing.", h.bodies()[0])
        h.run(10, "off", differences=[])
        self.assertEqual(len(h.sent), 1)       # checks off and no verdict on picture and sound: nothing is claimed
        h.run(10, "ok", differences=["picture is 720x576"])
        h.run(10, "ok", differences=[])
        self.assertIn("Content as expected again", h.bodies()[-1])

    def test_not_checked_is_sent_only_when_the_detector_raises_it_and_the_rule_asks(self):
        alarm = {"code": "CONTENT_CHECK_UNAVAILABLE", "priority": 3, "since": T0}
        h = self.harness(alarms=True, priorities=[3])
        h.run(20, "unavailable", reason="encrypted")
        self.assertEqual(h.sent, [])
        h.run(20, "unavailable", reason="encrypted", alarms=[alarm])
        self.assertEqual(len(h.sent), 1)
        self.assertIn("Content not checked: encrypted.", h.bodies()[0])
        h.run(20)
        self.assertIn("Content checked again", h.bodies()[1])

    def test_mute(self):
        h = self.harness()
        h.notifier.mutes.add_mute(new_mute({"stream_id": "a", "duration_s": 60}, h.now), h.now)
        h.run(50, "fault", black_since=h.now)
        self.assertEqual(h.sent, [])
        h.run(30, "fault", black_since=h.now - 50)
        self.assertEqual(len(h.sent), 1)       # still black when the mute ends: announced once

    def test_maintenance(self):
        h = self.harness()
        end = h.now + 60
        h.notifier.planned = lambda sid, now: {"name": "w", "until": end} if now < end else None
        h.run(50, "fault", black_since=h.now)
        h.run(5)
        self.assertEqual(h.sent, [])

    def test_repeat_window(self):
        h = self.harness(repeat_window_s=600)
        for _ in range(3):
            h.run(10, "fault", black_since=h.now)
            h.run(10)
        self.assertEqual(len(h.sent), 2)       # the first fault and its end
        h.run(700)
        self.assertIn("Black picture repeated 2×", h.bodies()[-1])

    def test_email_renders(self):
        h = self.harness()
        h.notifier.settings["channels"] = [{"id": "aaaaaaaa", "type": "email", "name": "mail", "enabled": True,
                                            "to": ["noc@example.org"]}]
        from streamscope.notify import render
        item = {"severity": "critical", "subject": "Channel A", "title": "Black picture", "text": "The picture is black.",
                "meta": ["P1 · BLACK_PICTURE"], "ts": h.now, "since": h.now - 30, "link": "", "code": "BLACK_PICTURE",
                "priority": 1}
        _url, payload = render(h.notifier.settings["channels"][0], [item], h.notifier.settings)
        self.assertIn("ongoing", payload["text"] + payload.get("html", ""))


if __name__ == "__main__":
    unittest.main()
