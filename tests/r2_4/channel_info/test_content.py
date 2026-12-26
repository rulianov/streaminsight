"""2.4.0: `content.differences` of a channel and the CONTENT_CHANGED record (Docker)."""
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path

from streamscope import channel_settings, channel_status, service_info
from streamscope import service_state as S
from streamscope.monitor import MonitorManager

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "expected_content.json").read_text())
EXPECTED, CASES = FIXTURE["expected"], FIXTURE["cases"]


def item(info=None, status="running", **more):
    return {"id": "a", "name": "A", "status": status, "enabled": True,
            "service_info": copy.deepcopy(info or CASES["unchanged"]["service_info"]), **more}


class ContentOf(unittest.TestCase):
    def test_matches_and_differs_without_a_state(self):
        self.assertEqual(service_info.content_of(EXPECTED, item()), {"v": 1, "differences": []})
        got = service_info.content_of(EXPECTED, item(CASES["hd_to_sd"]["service_info"]))
        self.assertEqual(got, {"v": 1, "differences": CASES["hd_to_sd"]["differences"]})
        self.assertNotIn("state", got)

    def test_nothing_to_say(self):
        self.assertIsNone(service_info.content_of(None, item()))
        self.assertIsNone(service_info.content_of(EXPECTED, item(status="reconnecting")))
        self.assertIsNone(service_info.content_of(EXPECTED, item(CASES["no_signal"]["service_info"])))
        self.assertIsNone(service_info.content_of(EXPECTED, {"status": "running"}))

    def test_a_value_not_known_yet_is_not_a_match(self):
        self.assertIsNone(service_info.content_of(EXPECTED, item(CASES["size_not_known"]["service_info"])))

    def test_status_is_degraded(self):
        tracker = S.ServiceTracker()
        for second in range(60):
            tracker.update(time.time() - 59 + second, 0)
        one = item(CASES["lost_language"]["service_info"], service=tracker.snapshot())
        one["content"] = service_info.content_of(EXPECTED, one)
        got = channel_status.derive(one, time.time())
        self.assertIn("CONTENT_CHANGED", got["causes"])
        self.assertEqual((got["state"], got["content"]["state"]), ("degraded", "fault"))


class Manager(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        config = root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(root), "database": str(root / "test.db"),
                                      "streams": [{"id": "a", "name": "A", "url": "udp://239.0.0.1:1234"}]}))
        self.manager = MonitorManager(config)
        self.info = CASES["unchanged"]["service_info"]
        manager = self
        self.manager.workers["a"] = type("Worker", (), {"state": lambda _self: item(manager.info)})()
        self.clock = 1000.0

    def save(self, expected):
        store = channel_settings.SqliteSettings(self.manager)
        store.put("a", store.get("a")[0], {"expected": expected})

    def check(self):
        self.clock += self.manager.CONTENT_CHECK_S
        return self.manager.content_alarms(self.clock)

    def records(self):
        return [r for r in self.manager.store.db.execute("SELECT code, priority, message FROM alarms").fetchall()]

    def test_streams_carry_content_only_with_a_saved_state(self):
        self.assertNotIn("content", self.manager.streams()[0])
        self.save(EXPECTED)
        self.assertEqual(self.manager.streams()[0]["content"], {"v": 1, "differences": []})
        self.assertEqual(self.manager.status()["streams"][0]["content"], {"v": 1, "differences": []})
        self.info = CASES["hd_to_sd"]["service_info"]
        self.assertEqual(self.manager.status(lite=True)["streams"][0]["content"]["differences"],
                         CASES["hd_to_sd"]["differences"])

    def test_one_record_per_change(self):
        self.save(EXPECTED)
        self.info = CASES["hd_to_sd"]["service_info"]
        self.assertEqual([self.check() for _ in range(4)], [0, 1, 0, 0])
        code, priority, message = self.records()[0]
        self.assertEqual((code, priority, message), ("CONTENT_CHANGED", 2, CASES["hd_to_sd"]["differences"][0]["text"]))
        self.info = CASES["no_signal"]["service_info"]         # a short loss of signal is not the end of the change
        self.check()
        self.info = CASES["hd_to_sd"]["service_info"]
        self.check(), self.check()
        self.assertEqual(len(self.records()), 1)
        self.info = CASES["unchanged"]["service_info"]
        self.check()
        self.info = CASES["hd_to_sd"]["service_info"]
        self.check(), self.check()
        self.assertEqual(len(self.records()), 2)
