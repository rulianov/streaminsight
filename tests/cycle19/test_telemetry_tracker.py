"""Cycle 19 WS1: recent telemetry-loss semantics (design A.4/A.5). Run: PYTHONPATH=src:tests python3 -m unittest discover tests/cycle19"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from streamscope import monitor, notify
from streamscope.health import EVENT_INTERVAL_S, HealthSampler, TelemetryLossTracker
from streamscope.monitor import MonitorManager


class Tracker(unittest.TestCase):
    def test_increase_is_recent_with_its_time_then_ages_out_but_lifetime_is_kept(self):
        t = TelemetryLossTracker(600)
        self.assertEqual(t.observe([{"id": "a", "telemetry_drops": 0}], 1000.0), {})
        self.assertEqual(t.observe([{"id": "a", "telemetry_drops": 5}], 1005.0), {"a": 5})
        self.assertEqual((t.recent("a", 1005.0), t.last_at("a")), (5, 1005.0))
        self.assertEqual(t.observe([{"id": "a", "telemetry_drops": 5}], 1010.0), {})
        self.assertEqual(t.recent("a", 1604.0), 5)
        self.assertEqual(t.recent("a", 1606.0), 0)                       # out of the window
        self.assertEqual(t.last_at("a"), 1005.0)                         # still known as "lost earlier"

    def test_first_sighting_above_zero_is_a_baseline_not_recent(self):
        """The lab case: 16 lost on 2026-11-18, the page opened days later must not alert."""
        t = TelemetryLossTracker(600)
        t.observe([{"id": "SPORTS1-VVC", "telemetry_drops": 16}], 1000.0)
        self.assertEqual((t.recent("SPORTS1-VVC", 1000.0), t.last_at("SPORTS1-VVC")), (0, None))
        t.observe([{"id": "SPORTS1-VVC", "telemetry_drops": 19}], 1005.0)
        self.assertEqual(t.recent("SPORTS1-VVC", 1005.0), 3)

    def test_a_lower_value_is_a_child_restart_and_counts_the_new_childs_own_loss(self):
        t = TelemetryLossTracker(600)
        t.observe([{"id": "a", "telemetry_drops": 10}], 1000.0)
        self.assertEqual(t.observe([{"id": "a", "telemetry_drops": 0}], 1005.0), {})    # restarted: rebaseline at 0
        self.assertEqual(t.observe([{"id": "a", "telemetry_drops": 2}], 1010.0), {"a": 2})
        t.observe([{"id": "a", "telemetry_drops": 7}], 1015.0)
        self.assertEqual(t.observe([{"id": "a", "telemetry_drops": 3}], 1020.0), {"a": 3})  # restarted and already lost 3
        self.assertEqual(t.recent("a", 1020.0), 2 + 5 + 3)

    def test_unknown_ids_are_forgotten_and_missing_fields_are_zero(self):
        t = TelemetryLossTracker(600)
        t.observe([{"id": "a", "telemetry_drops": 1}, {"id": "b"}], 1000.0)
        t.observe([{"id": "a", "telemetry_drops": 4}, {"id": "b"}], 1001.0)
        t.observe([{"id": "b"}], 1002.0)
        self.assertEqual((t.recent("a", 1002.0), t.last_at("a")), (0, None))
        self.assertNotIn("a", t.values)
        t.observe([{"id": "a", "telemetry_drops": 4}], 1003.0)                       # back: a new baseline
        self.assertEqual(t.recent("a", 1003.0), 0)


class FakeStore:
    def __init__(self):
        self.events = []

    def event(self, severity, source, code, message, timestamp=None):
        self.events.append((severity, source, code, message))


class Sampler(unittest.TestCase):
    def test_one_coalesced_event_per_input_per_interval(self):
        store = FakeStore()
        rows = [{"id": "in1", "telemetry_drops": 0}]
        sampler = HealthSampler({}, store=store, receivers=lambda: rows)
        clock = [10_000.0]
        with mock.patch("streamscope.health.time.time", lambda: clock[0]):
            sampler._detect_telemetry(sampler.observe_receivers(clock[0]))
            for value in (3, 5, 9):                                           # 3 at once, then 2 + 4 within the minute
                rows[0]["telemetry_drops"] = value
                clock[0] += 5
                sampler._detect_telemetry(sampler.observe_receivers(clock[0]))
            self.assertEqual(store.events, [("warning", "receiver", "TELEMETRY_LOSS",
                                             "in1: 3 receiver update(s) lost; StreamInsight did not read the receiver's telemetry in time")])
            clock[0] += EVENT_INTERVAL_S
            sampler._detect_telemetry(sampler.observe_receivers(clock[0]))   # no new loss, the pending 6 are flushed
            self.assertEqual(len(store.events), 2)
            self.assertIn("in1: 6 receiver update(s) lost", store.events[1][3])
            clock[0] += EVENT_INTERVAL_S
            sampler._detect_telemetry(sampler.observe_receivers(clock[0]))
            self.assertEqual(len(store.events), 2)

    def test_braces_in_an_input_id_do_not_break_the_message(self):
        store = FakeStore()
        rows = [{"id": "x{0}", "telemetry_drops": 0}]
        sampler = HealthSampler({}, store=store, receivers=lambda: rows)
        sampler._detect_telemetry(sampler.observe_receivers(1.0))
        rows[0]["telemetry_drops"] = 2
        sampler._detect_telemetry(sampler.observe_receivers(2.0))
        self.assertTrue(store.events[0][3].startswith("x{0}: 2 receiver update(s) lost"))

    def test_notification_label(self):
        self.assertEqual(notify.HEALTH["TELEMETRY_LOSS"], "Receiver telemetry lost")
        self.assertNotIn("TELEMETRY_LOSS", notify.STATEFUL_HEALTH)


class Manager(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        config = root / "config.json"
        config.write_text(json.dumps({"database": str(root / "db.sqlite"), "capture_dir": str(root / "captures"), "streams": [],
                                      "telemetry_recent_s": 600}))
        self.manager = MonitorManager(config)
        self.rows = [
            {"id": "a", "status": "running", "enabled": True, "telemetry_drops": 0, "metrics": {}},
            {"id": "b", "status": "running", "enabled": True, "telemetry_drops": 16, "metrics": {}},
        ]
        self.manager.streams = lambda: [dict(r) for r in self.rows]

    def tearDown(self):
        self.manager.store.db.close()
        self.dir.cleanup()

    def health_at(self, t):
        with mock.patch.object(monitor.time, "time", lambda: t):
            return self.manager.health(900)

    def test_health_rows_and_window(self):
        self.manager.health_sampler.observe_receivers(1000.0)
        self.rows[0]["telemetry_drops"] = 5
        self.manager.health_sampler.observe_receivers(1005.0)
        h = self.health_at(1010.0)
        self.assertEqual(h["telemetry_window_s"], 600)
        rows = {r["id"]: r for r in h["receivers"]}
        self.assertEqual((rows["a"]["telemetry_drops"], rows["a"]["telemetry_drops_recent"], rows["a"]["telemetry_drops_last_at"]), (5, 5, 1005.0))
        self.assertEqual((rows["b"]["telemetry_drops"], rows["b"]["telemetry_drops_recent"], rows["b"]["telemetry_drops_last_at"]), (16, 0, None))
        keys = list(rows["a"])
        self.assertEqual(keys[keys.index("telemetry_drops"):keys.index("telemetry_drops") + 4],
                         ["telemetry_drops", "telemetry_drops_recent", "telemetry_drops_last_at", "telemetry_error"])
        later = {r["id"]: r for r in self.health_at(1606.0)["receivers"]}
        self.assertEqual((later["a"]["telemetry_drops"], later["a"]["telemetry_drops_recent"]), (5, 0))

    def test_manager_wires_receivers_and_storage(self):
        sampler = self.manager.health_sampler
        self.assertIsNotNone(sampler.storage)
        self.assertEqual(sampler.storage.interval_s, 300)
        self.assertEqual(sampler.storage.timeout_s, 60)
        self.assertEqual(sampler.storage.max_entries, 2_000_000)
        self.assertEqual([r["id"] for r in sampler.receivers()], ["a", "b"])
        keys = [c["key"] for c in sampler.storage.spec["categories"]]
        self.assertEqual(keys, ["captures", "uploads", "pq", "cache", "database", "data_other"])


if __name__ == "__main__":
    unittest.main()
