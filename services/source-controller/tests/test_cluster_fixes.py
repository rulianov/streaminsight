"""Regressions found by the cycle 13 cluster test (archive/cycles-0-25:docs/cycle13-test-results.md F-1, F-2, F-3)."""
from __future__ import annotations

import asyncio
import unittest

from source_controller import podview as pv
from source_controller.caches import Caches
from source_controller.ingest import KvIngest
from source_controller.kvcache import KvCache
from source_controller.metrics import Metrics
from source_controller.sizer import Observation, Sizer
from source_controller.workqueue import WorkQueue
from source_controller.config import Config

from .fakes import Rig, livesource, Clock


class LoginTests(unittest.TestCase):
    def test_F1_the_kopf_registry_has_a_login_handler_and_the_event_handlers(self):
        import kopf
        from kopf._core.intents.causes import Activity
        from source_controller.operator import build_registry
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        registry = build_registry(Caches(), WorkQueue(), loop, Config())
        self.assertGreaterEqual(len(registry._activities.get_handlers(Activity.AUTHENTICATION)), 1,
                                "without a login handler kopf never authenticates and delivers no watch event")
        self.assertEqual(len(kopf.OperatorRegistry()._activities.get_handlers(Activity.AUTHENTICATION)), 0)    # the trap itself
        resources = list(registry._watching.get_all_handlers())
        self.assertGreaterEqual(len(resources), 4)                                      # cr, pods, nodes, proberollouts


class KvShapeTests(unittest.TestCase):
    WEIRD = [[], "text", 5, {"metrics": []}, {"metrics": "x", "pod_uid": "u"}, {"pod_uid": "u", "status": "running", "cgroup": [], "published_at": "yesterday"},
             {"pod_uid": "u", "metrics": {"bitrate_bps": "fast"}, "cgroup": {"memory_current": "1", "oom_kill": True}}, {"pod_uid": 7, "recording": {"a": 1}}]

    def test_F2_odd_values_never_raise(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        ingest = KvIngest(rig.caches, rig.kv, rig.sizer, rig.rec._ps, lambda cr: None, lambda cr: rig.caches.get_cr(cr)["spec"], rig.metrics)
        for value in self.WEIRD:
            for shadow in (True, False):
                ingest.on_entry(shadow, name, value)               # type: ignore[arg-type]
        ingest.on_entry(True, name, None)
        for value in self.WEIRD:
            if isinstance(value, dict):
                Observation.parse(True, value)

    def test_an_empty_or_new_bucket_entry_with_the_probe_shape_still_works(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        pod = rig.pods(name)[0]
        woke = []
        ingest = KvIngest(rig.caches, rig.kv, rig.sizer, rig.rec._ps, woke.append, lambda cr: rig.caches.get_cr(cr)["spec"], rig.metrics)
        ingest.on_entry(False, name, {"pod_uid": pv.uid(pod), "status": "running", "engine_hint": "probe", "metrics": {"bitrate_bps": 5e6}, "published_at": 1.0})
        self.assertEqual(woke, [name])                                                    # became `running`: make-before-break may be waiting
        self.assertTrue(rig.kv.get(name, pv.uid(pod)))


class ForeignPodBackoffTests(unittest.TestCase):
    def test_F3_foreign_pod_backs_off_to_the_resync_interval(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.kube.pods["probe-ls-la-0123456789"] = {"metadata": {"name": "probe-ls-la-0123456789", "uid": "x", "labels": {}}, "spec": {}}
        delays = [rig.step(name, start=False) for _ in range(12)]
        self.assertEqual(delays[:4], [5.0, 10.0, 20.0, 40.0])
        self.assertEqual(delays[-1], rig.cfg.resync_s)
        self.assertTrue(all(b >= a for a, b in zip(delays, delays[1:])))

    def test_the_counter_resets_once_the_pod_can_be_created(self):
        rig = Rig()
        name = rig.add(livesource())
        foreign = {"metadata": {"name": "probe-ls-la-0123456789", "uid": "x", "labels": {}}, "spec": {}}
        rig.kube.pods["probe-ls-la-0123456789"] = foreign
        rig.step(name, start=False), rig.step(name, start=False)
        del rig.kube.pods["probe-ls-la-0123456789"]
        rig.step(name)
        self.assertNotIn(name, rig.rec.foreign_attempts)


if __name__ == "__main__":
    unittest.main()
