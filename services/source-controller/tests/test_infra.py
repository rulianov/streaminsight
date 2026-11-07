"""Queue, limiters, listener ports, leader election, rollout pacing, status diff, metrics rendering."""
from __future__ import annotations

import unittest

from source_controller import consts as C
from source_controller.events import Recorder
from source_controller.kube import KubeError
from source_controller.leader import LeaderElector
from source_controller.limiter import EventLimiter, TokenBucket
from source_controller.metrics import Metrics
from source_controller.ports import PortAllocator
from source_controller.rollout import RolloutGate
from source_controller.statusbuild import conditions, merge_diff, quantize_measured
from source_controller.workqueue import WorkQueue

from .fakes import Clock, FakeKube
from source_controller.caches import Caches


class QueueTests(unittest.TestCase):
    def test_dedupe_and_dirty_requeue(self):
        q = WorkQueue(Clock())
        q.add("a"), q.add("a"), q.add("b")
        self.assertEqual((q.pop(), q.pop(), q.pop()), ("a", "b", None))
        q.add("a")                                        # `a` is still being processed: it must be queued again after done, not run concurrently
        self.assertIsNone(q.pop())
        q.done("a")
        self.assertEqual(q.pop(), "a")

    def test_add_after_wakes_later_and_the_earliest_wins(self):
        clock = Clock()
        q = WorkQueue(clock)
        q.add_after("a", 30), q.add_after("a", 10), q.add_after("a", 20)
        self.assertIsNone(q.pop())
        self.assertAlmostEqual(q.next_due_in(), 10)
        clock.advance(10)
        self.assertEqual(q.pop(), "a")
        q.done("a")
        clock.advance(100)
        self.assertIsNone(q.pop())                        # the later timers were superseded, not delivered again

    def test_depth(self):
        q = WorkQueue(Clock())
        q.add("a"), q.add_after("b", 5)
        self.assertEqual(q.depth(), 2)


class LimiterTests(unittest.TestCase):
    def test_token_bucket_burst_then_rate(self):
        clock = Clock(0.0)
        b = TokenBucket(10, 20, clock)
        self.assertEqual(sum(b.try_acquire() for _ in range(30)), 20)
        clock.advance(0.5)
        self.assertEqual(sum(b.try_acquire() for _ in range(30)), 5)
        self.assertAlmostEqual(b.wait_time(), 0.1)

    def test_event_limiter_per_cr_reason_and_total(self):
        clock = Clock(0.0)
        e = EventLimiter(600, 2, clock)
        self.assertTrue(e.allow("a", "OOM"))
        self.assertFalse(e.allow("a", "OOM"))            # same CR and reason inside 10 min
        self.assertTrue(e.allow("a", "Resized"))
        self.assertFalse(e.allow("b", "OOM"))             # total 2 per second spent
        clock.advance(1)
        self.assertTrue(e.allow("b", "OOM"))
        clock.advance(601)
        self.assertTrue(e.allow("a", "OOM"))

    def test_recorder_posts_events_k8s_io(self):
        clock = Clock(0.0)
        kube = FakeKube(Caches(), clock)
        rec = Recorder(kube, "ns", "me", 600, 10, Metrics(), clock)
        cr = {"metadata": {"name": "ls-x", "uid": "u"}}
        self.assertTrue(rec.emit(cr, "OOM", "boom"))
        self.assertFalse(rec.emit(cr, "OOM", "boom"))
        ev = kube.events[0]
        self.assertEqual((ev["apiVersion"], ev["type"], ev["reason"], ev["regarding"]["name"], ev["reportingController"]),
                         ("events.k8s.io/v1", "Warning", "OOM", "ls-x", "streaminsight.io/source-controller"))


class PortTests(unittest.TestCase):
    def test_lowest_free_port_per_node_and_no_duplicates(self):
        alloc = PortAllocator(20000, 20002)
        got = [alloc.allocate(f"cr{i}", ["n1"]) for i in range(4)]
        self.assertEqual(got, [("n1", 20000), ("n1", 20001), ("n1", 20002), None])
        self.assertEqual(alloc.allocate("cr1", ["n1"]), ("n1", 20001))      # stable
        alloc.release("cr1")
        self.assertEqual(alloc.allocate("cr9", ["n1"]), ("n1", 20001))      # the freed port is the lowest free one

    def test_spreads_over_nodes_by_ports_in_use(self):
        alloc = PortAllocator(20000, 29999)
        self.assertEqual(alloc.allocate("a", ["n1", "n2"]), ("n1", 20000))
        self.assertEqual(alloc.allocate("b", ["n1", "n2"]), ("n2", 20000))
        self.assertEqual(len({alloc.allocate(f"c{i}", ["n1", "n2"]) for i in range(10)}), 10)

    def test_rebuild_from_pod_annotations_after_a_restart(self):
        pods = [{"metadata": {"name": "p", "labels": {C.L_CR: "cr1"}, "annotations": {C.A_LISTEN_PORT: "20005"}}, "spec": {"nodeName": "n1"}},
                {"metadata": {"name": "q", "labels": {C.L_CR: "cr2"}, "annotations": {C.A_LISTEN_PORT: "20006"}}, "spec": {"nodeSelector": {"kubernetes.io/hostname": "n1"}}}]
        alloc = PortAllocator(20000, 29999)
        alloc.rebuild(pods)
        self.assertEqual((alloc.current("cr1"), alloc.current("cr2")), (("n1", 20005), ("n1", 20006)))
        self.assertEqual(alloc.allocate("new", ["n1"]), ("n1", 20000))
        self.assertNotIn(("n1", 20005), [alloc.allocate("x", ["n1"])])


class ConcurrencyTests(unittest.TestCase):
    """The reconcile workers are threads; the ingest runs on the event loop."""

    def test_port_allocation_from_many_threads_never_duplicates(self):
        import threading
        alloc = PortAllocator(20000, 20999)
        got, lock = [], threading.Lock()

        def work(i):
            for j in range(25):
                port = alloc.allocate(f"cr-{i}-{j}", ["n1", "n2"])
                with lock:
                    got.append(port)
        threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(got), 400)
        self.assertEqual(len(set(got)), 400)

    def test_sizer_and_kvcache_survive_concurrent_feed_and_decide(self):
        import threading
        from source_controller.config import Config
        from source_controller.kvcache import KvCache
        from source_controller.sizer import Observation, PodSizeState, Sizer
        clock = Clock()
        sizer, kv, errors = Sizer(Config(), clock), KvCache(clock), []
        ps = PodSizeState("u", 20, 10**9, started_at=clock.now - 3600)

        def feed():
            try:
                for i in range(3000):
                    clock.now += 0.01
                    sizer.observe("c", Observation("u", "running", 20e6 + i, 100, None, 0, clock.now), ps, clock.now)
                    kv.put(True, "c", {"pod_uid": "u", "status": "running", "engine_hint": "probe"})
            except Exception as exc:                                # noqa: BLE001
                errors.append(exc)

        def read():
            try:
                for _ in range(3000):
                    sizer.decide("c", ps, {"url": "srt://x:1"}, clock.now)
                    sizer.peak_bps("c"), kv.recording("c"), kv.is_running("c", "u")
            except Exception as exc:                                # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=feed), threading.Thread(target=read), threading.Thread(target=read)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])


class LeaderTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.kube = FakeKube(Caches(), self.clock)

    def elector(self, who):
        return LeaderElector(self.kube, "ns", "source-controller", who, 15, 10, 2, self.clock)

    def test_first_wins_second_waits_and_takes_over_after_expiry(self):
        a, b = self.elector("a"), self.elector("b")
        self.assertTrue(a.try_acquire_or_renew())
        self.assertFalse(b.try_acquire_or_renew())
        self.clock.advance(10)
        self.assertTrue(a.try_acquire_or_renew())                # renewal extends it
        self.clock.advance(10)
        self.assertFalse(b.try_acquire_or_renew())
        self.clock.advance(20)                                   # a stopped renewing: 15 s duration passed
        self.assertTrue(b.try_acquire_or_renew())
        self.assertEqual(b.transitions, 1)
        self.assertFalse(a.try_acquire_or_renew())               # the old leader learns it lost the Lease

    def test_failover_within_the_duration_after_a_clean_release(self):
        a, b = self.elector("a"), self.elector("b")
        a.try_acquire_or_renew()
        a.release()
        self.assertTrue(b.try_acquire_or_renew())

    def test_a_lost_race_is_not_leadership(self):
        a = self.elector("a")
        real = self.kube.replace_lease
        a.try_acquire_or_renew()
        self.kube.replace_lease = lambda *args: (_ for _ in ()).throw(KubeError(409, "conflict"))   # type: ignore[assignment]
        from source_controller.kube import Conflict
        self.kube.replace_lease = lambda *args: (_ for _ in ()).throw(Conflict())                    # type: ignore[assignment]
        self.assertFalse(a.try_acquire_or_renew())
        self.kube.replace_lease = real                                                               # type: ignore[assignment]

    def test_api_errors_keep_leadership_only_until_the_lease_would_expire(self):
        a = self.elector("a")
        a.try_acquire_or_renew()
        self.kube.get_lease = lambda *args: (_ for _ in ()).throw(KubeError(500, "boom"))            # type: ignore[assignment]
        self.clock.advance(5)
        self.assertTrue(a.try_acquire_or_renew())
        self.clock.advance(12)
        self.assertFalse(a.try_acquire_or_renew())


class RolloutTests(unittest.TestCase):
    def cr(self, **labels):
        return {"metadata": {"name": "x", "labels": labels}}

    def test_five_percent_but_at_least_one_and_idempotent(self):
        gate = RolloutGate(5)
        self.assertEqual([gate.limit(n) for n in (1, 13, 20, 21, 2000)], [1, 1, 1, 2, 100])
        self.assertEqual(gate.request("a", 13, None, False, 0), (True, ""))
        self.assertEqual(gate.request("a", 13, None, False, 0), (True, ""))
        self.assertFalse(gate.request("b", 13, None, False, 0)[0])
        gate.release("a")
        self.assertTrue(gate.request("b", 13, None, False, 0)[0])

    def test_paused_and_canary(self):
        gate = RolloutGate(50)
        self.assertEqual(gate.request("a", 10, {"spec": {"paused": True}}, False, 0), (False, "rollout paused"))
        canary = {"spec": {"canarySelector": {"matchLabels": {"canary": "yes"}}}}
        self.assertFalse(gate.request("a", 10, canary, False, 2)[0])
        self.assertTrue(gate.request("c", 10, canary, True, 2)[0])
        self.assertTrue(gate.request("a", 10, canary, False, 0)[0])
        self.assertTrue(RolloutGate.selects({"matchLabels": {"canary": "yes"}}, self.cr(canary="yes")))
        self.assertFalse(RolloutGate.selects({"matchLabels": {"canary": "yes"}}, self.cr()))


class StatusBuildTests(unittest.TestCase):
    def test_transition_time_only_moves_on_a_status_change(self):
        first = conditions(None, [("Scheduled", "True", "Scheduled", "")], 1_800_000_000)
        again = conditions(first, [("Scheduled", "True", "Scheduled", "")], 1_800_000_500)
        self.assertEqual(first, again)
        changed = conditions(first, [("Scheduled", "False", "Unschedulable", "no node")], 1_800_000_900)
        self.assertNotEqual(changed[0]["lastTransitionTime"], first[0]["lastTransitionTime"])

    def test_measured_is_rewritten_only_when_a_bucket_changes(self):
        prev = {"bitrateBps": 38_200_000, "peakBitrateBps": 41_000_000, "workingSetBytes": 1, "observedTime": "t0"}
        near = {"bitrateBps": 38_900_000, "peakBitrateBps": 41_500_000, "workingSetBytes": 999, "observedTime": "t1"}
        self.assertEqual(quantize_measured(prev, near, __import__("source_controller.model", fromlist=["Model"]).Model()), prev)
        far = {**near, "bitrateBps": 31_000_000}
        self.assertEqual(quantize_measured(prev, far, __import__("source_controller.model", fromlist=["Model"]).Model()), far)

    def test_merge_diff(self):
        prev = {"phase": "Pending", "podName": "p", "sizing": {"cpu": "1m", "applied": False}, "conditions": [{"a": 1}]}
        new = {"phase": "Running", "sizing": {"cpu": "1m", "applied": True}, "conditions": [{"a": 1}]}
        self.assertEqual(merge_diff(prev, new), {"phase": "Running", "podName": None, "sizing": {"applied": True}})
        self.assertEqual(merge_diff(new, new), {})


class MetricsTests(unittest.TestCase):
    def test_render_counters_gauges_and_histogram(self):
        m = Metrics()
        m.inc("si_pod_actions_total", action="create")
        m.set("si_leader", 1)
        m.observe("si_reconcile_duration_seconds", 0.02)
        m.observe("si_reconcile_duration_seconds", 100)
        text = m.render()
        self.assertIn('si_pod_actions_total{action="create"} 1', text)
        self.assertIn("si_leader 1", text)
        self.assertIn('si_reconcile_duration_seconds_bucket{le="0.05"} 1', text)
        self.assertIn('si_reconcile_duration_seconds_bucket{le="+Inf"} 2', text)
        self.assertIn("si_reconcile_duration_seconds_count 2", text)
        m.clear("si_leader")
        self.assertNotIn("si_leader", m.render())


if __name__ == "__main__":
    unittest.main()
