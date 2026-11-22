"""Cycle 19 (design A.4, container wiring): receiver rows carry `telemetry_drops_recent` / `telemetry_drops_last_at`, the leader's engine emits
TELEMETRY_LOSS with the monolith's code, text and coalescing. The API and runtime wiring needs PostgreSQL (HS_TEST_DB_URL)."""
from __future__ import annotations

import unittest
from pathlib import Path

from health_service import report as R
from health_service.engine import CLUSTER, Engine
from health_service.rules_vendored import EVENT_INTERVAL_S
from health_service.telemetry_vendored import TelemetryLossTracker
from zoneinfo import ZoneInfo

from .helpers import T0, Stack, needs_db

HERE = Path(__file__).resolve()
MONOLITH = HERE.parents[3] / "src" / "streamscope" / "health.py"


def item(i, drops, enabled=True):
    return {"id": i, "status": "running", "enabled": enabled, "telemetry_drops": drops, "metrics": {}}


class Rows(unittest.TestCase):
    def test_new_fields_follow_telemetry_drops_and_old_shape_without_a_tracker(self):
        t = TelemetryLossTracker(600)
        t.observe([item("a", 0)], 100.0)
        t.observe([item("a", 4)], 105.0)
        row = R.receivers([item("a", 4)], telemetry=t, now=110.0)[0]
        keys = list(row)
        self.assertEqual(keys[keys.index("telemetry_drops"):keys.index("telemetry_drops") + 4],
                         ["telemetry_drops", "telemetry_drops_recent", "telemetry_drops_last_at", "telemetry_error"])
        self.assertEqual((row["telemetry_drops_recent"], row["telemetry_drops_last_at"]), (4, 105.0))
        old = R.receivers([item("a", 4)])[0]
        self.assertNotIn("telemetry_drops_recent", old)
        self.assertEqual(list(old)[-2:], ["telemetry_error", "snapshot_age_s"])


class Events(unittest.TestCase):
    def engine(self):
        return Engine(lambda: ZoneInfo("America/New_York"), lambda: False)

    def test_coalesced_like_the_monolith(self):
        e = self.engine()
        r1 = e.process_cluster(T0, [], telemetry={"SPORTS1-VVC": 3})
        self.assertEqual([(x.node, x.severity, x.source, x.code, x.message) for x in r1.events],
                         [(CLUSTER, "warning", "receiver", "TELEMETRY_LOSS",
                           "SPORTS1-VVC: 3 receiver update(s) lost; StreamInsight did not read the receiver's telemetry in time")])
        r2 = e.process_cluster(T0 + 5, [], telemetry={"SPORTS1-VVC": 2})
        self.assertEqual(r2.events, [])
        self.assertEqual(r2.state["pending"]["TELEMETRY_LOSS:SPORTS1-VVC"], 2)         # persisted: survives a failover
        r3 = e.process_cluster(T0 + EVENT_INTERVAL_S + 1, [], telemetry={})
        self.assertEqual([x.message.split(";")[0] for x in r3.events], ["SPORTS1-VVC: 2 receiver update(s) lost"])
        self.assertIsNone(e.process_cluster(T0 + 2 * EVENT_INTERVAL_S + 2, [], telemetry={}))

    @unittest.skipUnless(MONOLITH.is_file(), "monolith source not available")
    def test_same_events_as_the_monolith_sampler(self):
        import sys
        from unittest import mock
        sys.path.insert(0, str(MONOLITH.parents[1]))
        try:
            from streamscope import health as H
        finally:
            sys.path.pop(0)

        class Store:
            def __init__(self):
                self.events = []

            def event(self, severity, source, code, message, timestamp=None):
                self.events.append((severity, source, code, message))
        store, e = Store(), self.engine()
        sampler = H.HealthSampler({}, store=store)
        out = []
        steps = [{"a": 1}, {"a": 2, "b{x}": 5}, {}, {"b{x}": 1}, {}, {}, {"a": 7}]
        for n, fresh in enumerate(steps):
            t = T0 + n * 31.0
            with mock.patch.object(H.time, "time", lambda t=t: t):
                sampler._detect_telemetry(fresh)
            res = e.process_cluster(t, [], telemetry=fresh)
            out += [(x.severity, x.source, x.code, x.message) for x in (res.events if res else [])]
        self.assertEqual(out, store.events)
        self.assertGreaterEqual(len(out), 4)


@needs_db
class Wiring(unittest.TestCase):
    def setUp(self):
        self.s = Stack(env={"HS_STORAGE_CATEGORIES": "[]"})
        self.s.activate()

    def tearDown(self):
        self.s.close()

    def test_leader_emits_from_the_composed_rows(self):
        rows = [item("in1", 0)]
        self.s.runtime.kcache.crs_at = 1.0
        import health_service.runtime as rt
        original = rt.compose
        rt.compose = lambda crs, feed, now, *a: [{"enabled": True, "public": dict(r)} for r in rows]
        try:
            self.s.runtime.periodic(self.s.clock(), "si.v1.health.shadow.event")
            rows[0]["telemetry_drops"] = 4
            self.s.clock.t += 5
            self.s.runtime.periodic(self.s.clock(), "si.v1.health.shadow.event")
        finally:
            rt.compose = original
        events = [e for e in self.s.events() if e["code"] == "TELEMETRY_LOSS"]
        self.assertEqual([(e["node"], e["message"].split(";")[0]) for e in events], [("cluster", "in1: 4 receiver update(s) lost")])


if __name__ == "__main__":
    unittest.main()
