"""Cluster test round 3 (1.0.3): F-10 Lease release on SIGTERM, F-13 NoMulticastNode / si_sources_unschedulable, F-14 patch accounting, F-12 rollout status."""
from __future__ import annotations

import unittest

from source_controller.caches import Caches
from source_controller.leader import LeaderElector
from source_controller.metrics import Metrics

from .fakes import Clock, FakeKube, IMAGE, Rig, livesource


class LeaseReleaseTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.kube = FakeKube(Caches(), self.clock)

    def elector(self, who):
        return LeaderElector(self.kube, "ns", "source-controller", who, 15, 10, 2, self.clock)

    def test_F10_release_frees_the_lease_at_once_and_never_renews_again(self):
        a, b = self.elector("a"), self.elector("b")
        self.assertTrue(a.try_acquire_or_renew())
        self.assertFalse(b.try_acquire_or_renew())
        self.clock.advance(3)                                   # SIGTERM 3 s after the last renewal: the Lease would have 12 s to run
        a.release()
        spec = self.kube.leases["source-controller"]["spec"]
        self.assertEqual((spec["holderIdentity"], spec["leaseDurationSeconds"]), (None, 1))
        self.assertTrue(b.try_acquire_or_renew(), "the standby must not wait for the 15 s expiry")
        self.assertFalse(a.try_acquire_or_renew(), "a released elector must not renew or take the Lease back")
        self.assertFalse(a.leader)
        self.assertEqual(self.kube.leases["source-controller"]["spec"]["holderIdentity"], "b")

    def test_release_works_even_after_a_transient_loss_of_the_leader_flag(self):
        a = self.elector("a")
        a.try_acquire_or_renew()
        a.leader = False
        a.release()
        self.assertIsNone(self.kube.leases["source-controller"]["spec"]["holderIdentity"])

    def test_release_does_not_steal_or_clear_another_holders_lease(self):
        a, b = self.elector("a"), self.elector("b")
        a.try_acquire_or_renew()
        self.clock.advance(20)
        b.try_acquire_or_renew()
        a.release()
        self.assertEqual(self.kube.leases["source-controller"]["spec"]["holderIdentity"], "b")


class MulticastConditionTests(unittest.TestCase):
    def test_F13a_NoMulticastNode_stays_visible_on_every_pass(self):
        rig = Rig()
        rig.caches.nodes.clear()
        name = rig.add(livesource("ls-x-1", "x", url="udp://239.1.1.10:5000", interface="bond9"))
        for _ in range(5):
            rig.step(name, start=False)
            conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
            self.assertEqual((conds["ConfigValid"]["status"], conds["ConfigValid"]["reason"]), ("False", "NoMulticastNode"))
        rig.caches.upsert_node({"metadata": {"name": "n", "labels": {"streaminsight.io/multicast": "true", "streaminsight.io/if-media": "bond9"}}})
        rig.step(name, start=False)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["ConfigValid"]["status"], "True")

    def test_F13b_unschedulable_gauge_is_exported_with_and_without_unschedulable_sources(self):
        rig = Rig()
        rig.rec.census()
        self.assertIn('si_sources_unschedulable{reason="none"} 0', rig.metrics.render())
        rig.caches.nodes.clear()
        name = rig.add(livesource("ls-x-1", "x", url="udp://239.1.1.10:5000", interface="bond9"))
        rig.step(name, start=False)
        rig.step(name, start=False)
        rig.rec.census()
        text = rig.metrics.render()
        self.assertIn('si_sources_unschedulable{reason="NoMulticastNode"} 1', text)          # fixed label set, the scheduler text stays in the CR (F-13c)
        self.assertNotIn("nodes are available", text)

    def test_label_values_are_escaped(self):
        m = Metrics()
        m.set("g", 1, reason='he said "no"\nand\\left')
        self.assertIn('g{reason="he said \\"no\\" and\\\\left"} 1', m.render())


class StatusAccountingTests(unittest.TestCase):
    def test_F14_every_status_patch_is_attributed_to_fields_and_a_quiet_cr_writes_nothing(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 4)
        self.assertGreater(rig.metrics.total("si_status_patch_fields_total"), 0)
        self.assertGreater(rig.metrics.get("si_status_patch_fields_total", field="phase"), 0)
        before = len(rig.kube.writes("patch_status"))
        for _ in range(20):
            rig.clock.advance(60)                              # an hour of nothing happening
            rig.rec.reconcile(name)
        self.assertEqual(len(rig.kube.writes("patch_status")), before)


class RolloutStatusTests(unittest.TestCase):
    def test_F12_status_follows_the_pods_immediately(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(3)]
        for n in names:
            rig.settle(n, 2)
        self.assertIsNone(rig.rec.rollout_status())
        new_image = IMAGE.replace("1.1.0", "1.2.0")
        rig.caches.set_rollout({"metadata": {"name": "default"}, "spec": {"image": new_image}})
        self.assertEqual(rig.rec.rollout_status(), {"phase": "Progressing", "updated": 0, "total": 3, "failed": 0})


if __name__ == "__main__":
    unittest.main()


class UnschedulableClassTests(unittest.TestCase):
    def test_F13c_fixed_label_set(self):
        from source_controller.reconciler import unschedulable_class as uc
        cfg = lambda r: {"conditions": [{"type": "ConfigValid", "reason": r}]}
        self.assertEqual(uc({**cfg("NoMulticastNode"), "reason": "whatever"}), "NoMulticastNode")
        self.assertEqual(uc({"reason": "0/1 nodes are available: 1 Insufficient cpu."}), "InsufficientCPU")
        self.assertEqual(uc({"reason": "0/1 nodes: 1 Insufficient memory. preemption: ..."}), "InsufficientMemory")
        self.assertEqual(uc({"reason": "0/1 nodes are available: 1 node(s) had untolerated taint"}), "Other")
        self.assertEqual(uc({}), "Other")
