"""Cycle 14 (1.1.0): `config.testInputs` (file:// loopback test input, default off) and the two new metrics (si_reconcile_e2e_seconds, si_watch_events_total)."""
from __future__ import annotations

import asyncio
import unittest

from source_controller import consts as C
from source_controller.config import Config
from source_controller.e2e import E2eTracker
from source_controller.metrics import Metrics
from source_controller.operator import build_registry
from source_controller.podspec import Refused, classify

from .fakes import Rig, livesource

FILE_URL = "file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=20"


class TestInputs(unittest.TestCase):
    def test_default_is_off_and_config_key_parses(self):
        self.assertFalse(Config().test_inputs)
        self.assertFalse(Config.from_mapping({}).test_inputs)
        self.assertTrue(Config.from_mapping({"testInputs": True}).test_inputs)
        self.assertFalse(Config.load({}).test_inputs)

    def test_classify_refuses_file_unless_enabled(self):
        with self.assertRaises(Refused) as ctx:
            classify({"url": FILE_URL})
        self.assertEqual(ctx.exception.reason, "TestInputDisabled")
        self.assertEqual(classify({"url": FILE_URL}, test_inputs=True), C.CLASS_CNI)
        for bad in ("file://host/etc/x", "file:relative"):
            with self.assertRaises(Refused):
                classify({"url": bad}, test_inputs=True)

    def test_other_schemes_are_unchanged_by_the_flag(self):
        for flag in (False, True):
            self.assertEqual(classify({"url": "srt://203.0.113.5:9000"}, flag), C.CLASS_CNI)
            self.assertEqual(classify({"url": "udp://239.1.1.1:5000", "interface": "bond0"}, flag), C.CLASS_MULTICAST)
            with self.assertRaises(Refused):
                classify({"url": "rtmp://x/y"}, flag)

    def test_refused_with_the_default_config_is_config_invalid_testinputdisabled(self):
        rig = Rig()
        name = rig.add(livesource(url=FILE_URL))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 0)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual((conds["ConfigValid"]["status"], conds["ConfigValid"]["reason"]), ("False", "TestInputDisabled"))

    def test_enabled_creates_a_cni_pod_without_host_network_or_ports(self):
        rig = Rig(test_inputs=True)
        name = rig.add(livesource(url=FILE_URL))
        rig.step(name)
        rig.step(name)
        pods = rig.pods(name)
        self.assertEqual(len(pods), 1)
        spec = pods[0]["spec"]
        self.assertFalse(spec.get("hostNetwork"))
        self.assertFalse(spec["containers"][0].get("ports"))
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"].get("conditions", [])}
        self.assertNotEqual(conds.get("ConfigValid", {}).get("status"), "False")


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class E2e(unittest.TestCase):
    def test_new_cr_and_spec_edits_are_timed_status_patches_are_not(self):
        m, clock = Metrics(), FakeClock()
        t = E2eTracker(m, clock)
        t.seen("a", 1)
        clock.now += 0.4
        self.assertAlmostEqual(t.finished("a"), 0.4)
        t.seen("a", 1)                              # the operator's own status patch: same generation
        self.assertIsNone(t.finished("a"))
        t.seen("a", 2)                              # a spec edit
        clock.now += 2.0
        self.assertAlmostEqual(t.finished("a"), 2.0)
        self.assertEqual(m.hist_count("si_reconcile_e2e_seconds"), 2)
        self.assertIn("si_reconcile_e2e_seconds_bucket", m.render())

    def test_the_first_event_starts_the_timer_later_ones_do_not_restart_it(self):
        m, clock = Metrics(), FakeClock()
        t = E2eTracker(m, clock)
        t.seen("a", 1)
        clock.now += 1
        t.seen("a", 2)
        clock.now += 1
        self.assertAlmostEqual(t.finished("a"), 2.0)

    def test_deleted_cr_is_forgotten(self):
        m, clock = Metrics(), FakeClock()
        t = E2eTracker(m, clock)
        t.seen("a", 1)
        t.gone("a")
        self.assertIsNone(t.finished("a"))


class WatchEvents(unittest.TestCase):
    def test_every_event_counts_by_kind_and_cr_events_feed_the_tracker(self):
        from source_controller.caches import Caches
        from source_controller.workqueue import WorkQueue
        m = Metrics()
        clock = FakeClock()
        tracker = E2eTracker(m, clock)
        caches, queue = Caches(), WorkQueue()
        registry = build_registry(caches, queue, asyncio.new_event_loop(), Config(), m, tracker)
        h = registry.si_handlers
        cr = livesource()
        asyncio.run(h["cr"]({"type": "ADDED", "object": {**cr, "metadata": {**cr["metadata"], "generation": 1}}}))
        asyncio.run(h["pod"]({"type": "ADDED", "object": {"metadata": {"name": "p", "labels": {C.L_MANAGED_BY: C.MANAGED_BY}}, "spec": {}}}))
        self.assertEqual(m.get("si_watch_events_total", kind="cr"), 1)
        self.assertEqual(m.get("si_watch_events_total", kind="pod"), 1)
        clock.now += 0.5
        self.assertAlmostEqual(tracker.finished(cr["metadata"]["name"]), 0.5)


class RolloutGauges(unittest.TestCase):
    def test_gate_peak_and_fleet_gauges_for_g7(self):
        from source_controller.rollout import RolloutGate
        gate = RolloutGate(5)
        self.assertEqual(gate.peak, 0)
        for n in ("a", "b", "c"):
            gate.request(n, 60, None, False, 0)
        self.assertEqual((gate.in_flight(), gate.peak), (3, 3))
        gate.release("a")
        gate.release("b")
        self.assertEqual((gate.in_flight(), gate.peak), (1, 3))          # the peak is kept
        gate.request("c", 60, None, False, 0)                              # idempotent: no new slot
        self.assertEqual(gate.peak, 3)

    def test_census_publishes_in_flight_peak_and_source_count(self):
        rig = Rig(test_inputs=True)
        for i in range(3):
            rig.add(livesource(name=f"ls-x{i}", source_id=f"x{i}", url=FILE_URL))
        rig.rec.gate.request("x", 3, None, False, 0)
        rig.rec.census()
        m = rig.rec.metrics
        self.assertEqual((m.get("si_rollout_in_flight"), m.get("si_rollout_in_flight_peak"), m.get("si_rollout_sources")), (1, 1, 3))


if __name__ == "__main__":
    unittest.main()
