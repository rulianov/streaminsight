import json
import unittest

from si_loadgen import guard as G
from si_loadgen.thresholds import Guard

PROM1 = """# TYPE apiserver_request_duration_seconds histogram
apiserver_request_duration_seconds_bucket{verb="POST",resource="pods",le="0.1"} 10
apiserver_request_duration_seconds_bucket{verb="POST",resource="pods",le="1"} 20
apiserver_request_duration_seconds_bucket{verb="POST",resource="pods",le="+Inf"} 20
apiserver_request_duration_seconds_bucket{verb="GET",resource="pods",le="0.1"} 1000
apiserver_request_duration_seconds_bucket{verb="GET",resource="pods",le="+Inf"} 1000
apiserver_request_duration_seconds_bucket{verb="LIST",scope="namespace",le="1"} 5
apiserver_request_duration_seconds_bucket{verb="LIST",scope="namespace",le="+Inf"} 5
apiserver_request_total{verb="POST",code="201"} 50
apiserver_request_total{verb="POST",code="500"} 1
"""
PROM2 = """apiserver_request_duration_seconds_bucket{verb="POST",resource="pods",le="0.1"} 10
apiserver_request_duration_seconds_bucket{verb="POST",resource="pods",le="1"} 30
apiserver_request_duration_seconds_bucket{verb="POST",resource="pods",le="+Inf"} 40
apiserver_request_duration_seconds_bucket{verb="GET",resource="pods",le="0.1"} 5000
apiserver_request_duration_seconds_bucket{verb="GET",resource="pods",le="+Inf"} 5000
apiserver_request_duration_seconds_bucket{verb="LIST",scope="namespace",le="1"} 5
apiserver_request_duration_seconds_bucket{verb="LIST",scope="namespace",le="+Inf"} 7
apiserver_request_total{verb="POST",code="201"} 80
apiserver_request_total{verb="POST",code="500"} 4
apiserver_request_total{verb="GET",code="429"} 3
"""


class Prom(unittest.TestCase):
    def test_parse_and_quantile(self):
        s = G.parse_prom(PROM1)
        self.assertEqual(len(s), 9)
        self.assertEqual(G.parse_prom('x{a="b\\"c"} 1.5\n')[0][1], {"a": 'b\\"c'})

    def test_mutating_p99_uses_only_mutating_verbs_and_the_delta(self):
        r = G.api_latency(PROM1, PROM2)
        # delta of POST buckets: <=0.1: 0, <=1: 10, +Inf: 20 -> 20 observations, the 99th percentile is beyond 1 s: the last finite bound
        self.assertEqual(r["api_mutating_p99_s"], 1)
        self.assertEqual(r["api_errors_60s"], 3 + 3)
        self.assertEqual(r["api_list_p99_s"], 1)

    def test_nothing_observed_is_none_not_zero(self):
        self.assertIsNone(G.quantile_delta({0.1: 5, float("inf"): 5}, {0.1: 5, float("inf"): 5}))
        self.assertNotIn("api_mutating_p99_s", G.api_latency(PROM2, PROM2))


def pod(ns, name, restarts=0, phase="Running", node="tsanalyzer", reason=None):
    return {"metadata": {"namespace": ns, "name": name, "uid": f"{ns}-{name}"}, "spec": {"nodeName": node},
            "status": {"phase": phase, "reason": reason, "containerStatuses": [{"restartCount": restarts}]}}


class Real(unittest.TestCase):
    def test_real_pod_incidents_ignore_bench_namespaces(self):
        t = [0.0]
        w = G.RealPodWatcher(clock=lambda: t[0])
        base = [pod("streaminsight-ingest", "probe-a"), pod("streaminsight-data", "nats-0"), pod("si-c14-bench", "c14-x")]
        self.assertEqual(w.observe(base), 0)
        self.assertEqual(w.observe(base), 0)
        self.assertEqual(w.observe([pod("streaminsight-ingest", "probe-a", restarts=1), pod("si-c14-bench", "c14-x", restarts=9)]), 1)
        self.assertEqual(w.observe([pod("streaminsight-ingest", "probe-a", restarts=1)]), 0)                       # the same restart is not counted twice
        self.assertEqual(w.observe([pod("streaminsight-ingest", "probe-a", restarts=1, phase="Failed", reason="Evicted")]), 1)

    def test_incidents_are_named(self):
        w = G.RealPodWatcher(clock=lambda: 0.0)
        w.observe([pod("streaminsight-ingest", "probe-a"), pod("streaminsight-data", "nats-0")])
        self.assertEqual(w.last_incidents, [])
        self.assertEqual(w.observe([pod("streaminsight-ingest", "probe-a", restarts=2), pod("streaminsight-data", "nats-0", phase="Failed", reason="Evicted")]), 2)
        self.assertEqual(sorted(w.last_incidents), ["streaminsight-data/nats-0 (Evicted)", "streaminsight-ingest/probe-a (restart 0 -> 2)"])
        self.assertEqual(w.observe([pod("streaminsight-ingest", "probe-a", restarts=2)]), 0)
        self.assertEqual(w.last_incidents, [])

    def test_ignored_namespaces_are_not_counted_but_every_other_namespace_still_is(self):
        w = G.RealPodWatcher(clock=lambda: 0.0, ignore_namespaces=["vdcm-monitor"])
        base = [pod("vdcm-monitor", "postgres-0"), pod("streaminsight-ingest", "probe-a")]
        self.assertEqual(w.observe(base), 0)
        self.assertEqual(w.observe([pod("vdcm-monitor", "postgres-0", restarts=2), pod("streaminsight-ingest", "probe-a")]), 0)       # restarts of the excluded namespace
        self.assertEqual(w.observe([pod("vdcm-monitor", "postgres-0", restarts=3, phase="Failed", reason="Evicted"), pod("streaminsight-ingest", "probe-a", restarts=1)]), 1)   # only the other namespace counts
        self.assertEqual(G.RealPodWatcher(ignore_namespaces=[""]).ignore_namespaces, frozenset())

    def test_pending_real_pod_is_an_incident_only_after_the_grace_and_not_if_pending_at_baseline(self):
        t = [0.0]
        w = G.RealPodWatcher(pending_grace_s=60, clock=lambda: t[0])
        w.observe([pod("streaminsight-ingest", "old", phase="Pending")])
        t[0] = 500
        self.assertEqual(w.observe([pod("streaminsight-ingest", "old", phase="Pending"), pod("streaminsight-ingest", "new", phase="Pending")]), 0)
        t[0] = 530
        self.assertEqual(w.observe([pod("streaminsight-ingest", "old", phase="Pending"), pod("streaminsight-ingest", "new", phase="Pending")]), 0)
        t[0] = 570
        self.assertEqual(w.observe([pod("streaminsight-ingest", "old", phase="Pending"), pod("streaminsight-ingest", "new", phase="Pending")]), 1)

    def test_real_sources_bad(self):
        states = {"a": {"status": "running", "metrics": {"socket_drops": 0, "receiver_lag_ms": 3}}, "b": {"status": "stopped"}, "c": {"status": "running", "metrics": {"socket_drops": 2}},
                  "d": {"status": "running", "metrics": {"receiver_lag_ms": 80}}, "e": {"status": "error"}}
        self.assertEqual(G.real_sources_bad(states, {"a", "b", "c", "d"}), 3)          # b left running, c drops, d lag; e was not running at baseline
        self.assertEqual(G.real_sources_bad({}, set()), 0)

    def test_counts_and_nats(self):
        pods = [pod("a", "1"), pod("a", "2", phase="Succeeded"), pod("a", "3", node="other"), pod("b", "4", phase="Pending")]
        self.assertEqual(G.count_nonterminal_pods(pods, "tsanalyzer"), 2)
        growth, reserved = G.shared_nats_growth({"storage": 52 * 2**20, "reserved_storage": 3000 * 2**20}, 50 * 2**20)    # the field names of the live nats-server /jsz
        self.assertEqual((growth, reserved), (2.0, 3000.0))
        growth, reserved = G.shared_nats_growth({"store": 52 * 2**20, "reserved_store": 3000 * 2**20}, 50 * 2**20)
        self.assertEqual((growth, reserved), (2.0, 3000.0))


class Loop(unittest.TestCase):
    def test_abort_runs_l1_once_publishes_every_tick_and_marks_settled(self):
        samples = [{"node_cpu_busy_pct": 40, "mem_available_gib": 40, "pods_nonterminal": 100},
                   {"node_cpu_busy_pct": 40, "mem_available_gib": 5, "pods_nonterminal": 200},
                   {"node_cpu_busy_pct": 41, "mem_available_gib": 5, "pods_nonterminal": 150},
                   {"node_cpu_busy_pct": 41, "mem_available_gib": 39, "pods_nonterminal": 104}]
        it = iter(samples)
        published, l1, settled = [], [], []
        loop = G.GuardLoop(lambda: next(it), published.append, l1.append, guard=Guard(), clock=lambda: 7.0,
                           baseline={"node_cpu_busy_pct": 40, "mem_available_gib": 40, "pods_nonterminal": 100}, set_settled=lambda: settled.append(1))
        states = [loop.tick().state for _ in range(4)]
        self.assertEqual(states, ["run", "abort", "abort", "abort"])
        self.assertEqual(len(l1), 1)
        self.assertIn("mem_available", l1[0])
        self.assertEqual(settled, [1])
        self.assertEqual(len(published), 4)
        self.assertEqual(published[0]["heartbeat"], 7.0)

    def test_heartbeat_staleness_for_the_reaper(self):
        cm = {"data": {"guard": json.dumps({"heartbeat": 100.0})}}
        self.assertFalse(G.heartbeat_stale(cm, 150.0))
        self.assertTrue(G.heartbeat_stale(cm, 191.0))
        self.assertTrue(G.heartbeat_stale({"data": {}}, 1.0))
        self.assertTrue(G.heartbeat_stale({"data": {"guard": "not json"}}, 1.0))


class Producers(unittest.TestCase):
    """D2/D3: the measures that had no producer, and the nodeprobe age."""

    def test_nodeprobe_age_counts_from_the_guard_start_until_the_first_sample(self):
        self.assertEqual(G.nodeprobe_age(100.0, 0.0, 70.0), 30.0)              # never heard: 30 s of silence since the guard started (HOLD at 20, ABORT at 60)
        self.assertEqual(G.nodeprobe_age(100.0, 95.0, 70.0), 5.0)
        g = Guard(clock=lambda: 0.0)
        self.assertEqual(g.evaluate({"nodeprobe_age_s": G.nodeprobe_age(100.0, 0.0, 70.0)}).state, "hold")
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"nodeprobe_age_s": G.nodeprobe_age(100.0, 0.0, 30.0)}).state, "abort")

    def test_bench_nats_pct(self):
        self.assertEqual(G.bench_nats_pct({"store": 3 * 2**30}, 4 * 2**30), 75.0)
        self.assertIsNone(G.bench_nats_pct({}, 4 * 2**30))
        self.assertEqual(G.parse_size_bytes("4Gi"), 4 * 2**30)
        self.assertEqual(G.parse_size_bytes("512Mi"), 512 * 2**20)
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"bench_nats_pct": 91}).state, "abort")
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"bench_nats_pct": 76}).state, "hold")

    def test_pg_backends_from_the_cnpg_metrics_and_the_current_primary(self):
        text = '# HELP cnpg_backends_total x\ncnpg_backends_total{datname="a",usename="u"} 12\ncnpg_backends_total{datname="b",usename="v"} 7\nother 1\n'
        self.assertEqual(G.pg_backends_from_metrics(text), 19)
        self.assertIsNone(G.pg_backends_from_metrics("other 1\n"))
        pods = [{"metadata": {"namespace": "streaminsight-data", "name": "si-pg-1", "labels": {"cnpg.io/cluster": "si-pg", "cnpg.io/instanceRole": "replica"}}, "status": {"phase": "Running", "podIP": "10.0.0.1"}},
                {"metadata": {"namespace": "streaminsight-data", "name": "si-pg-2", "labels": {"cnpg.io/cluster": "si-pg", "cnpg.io/instanceRole": "primary"}}, "status": {"phase": "Running", "podIP": "10.0.0.2"}},
                {"metadata": {"namespace": "other", "name": "x", "labels": {"cnpg.io/cluster": "si-pg", "cnpg.io/instanceRole": "primary"}}, "status": {"phase": "Running", "podIP": "10.9.9.9"}}]
        self.assertEqual(G.cnpg_primary_ip(pods, "streaminsight-data", "si-pg"), "10.0.0.2")       # si-pg-2 is the primary after a failover, not the hard-coded si-pg-1
        self.assertIsNone(G.cnpg_primary_ip(pods[:1], "streaminsight-data", "si-pg"))
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"pg_backends": 66}).state, "hold")
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"pg_backends": 81}).state, "abort")

    def test_udp_errors_over_baseline_with_a_given_g0_window(self):
        m = G.UdpErrorMonitor(baseline_per_60s=3)
        self.assertIsNone(m.observe(0, {"foo": 1}))                                      # no node sample yet: unmeasured
        self.assertEqual(m.observe(0, {"udp_rcvbuf_errors": 100, "udp_in_errors": 100}), 0)
        self.assertEqual(m.observe(30, {"udp_rcvbuf_errors": 102, "udp_in_errors": 102}), 1)      # 4 in the window minus the G0 window of 3
        self.assertEqual(m.observe(60, {"udp_rcvbuf_errors": 100, "udp_in_errors": 103}), 0)      # 3 in the window: at the baseline, not over
        self.assertGreater(m.observe(90, {"udp_rcvbuf_errors": 120, "udp_in_errors": 103}), 0)

    def test_udp_errors_exclude_the_benchs_own_sockets(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0)
        m.observe(0, {"udp_rcvbuf_errors": 10, "udp_in_errors": 10, "udp_bench_drops_total": 0})
        self.assertEqual(m.observe(10, {"udp_rcvbuf_errors": 510, "udp_in_errors": 510, "udp_bench_drops_total": 500}), 0)      # 500 bench drops, each charged to both counters
        self.assertEqual(m.observe(20, {"udp_rcvbuf_errors": 515, "udp_in_errors": 515, "udp_bench_drops_total": 500}), 10)    # 5+5 not explained by the bench: a real socket

    def test_udp_errors_learn_the_baseline_during_the_first_minutes(self):
        m = G.UdpErrorMonitor(learn_s=300)
        m.observe(0, {"udp_rcvbuf_errors": 0, "udp_in_errors": 0})
        self.assertEqual(m.observe(100, {"udp_rcvbuf_errors": 4, "udp_in_errors": 0}), 0)         # learning: measured, 0
        self.assertEqual(m.observe(299, {"udp_rcvbuf_errors": 4, "udp_in_errors": 0}), 0)
        self.assertEqual(m.observe(360, {"udp_rcvbuf_errors": 4, "udp_in_errors": 0}), 0)         # 4 was the worst window at G0
        self.assertEqual(m.observe(400, {"udp_rcvbuf_errors": 30, "udp_in_errors": 0}), 22)       # 26 in 60 s, 4 are baseline


class RealSources(unittest.TestCase):
    def test_socket_drops_are_baselined_at_the_first_observation(self):
        w = G.RealSourceWatcher()
        states = {"a": {"status": "running", "metrics": {"socket_drops": 500}}, "b": {"status": "running", "metrics": {"socket_drops": 0}}}
        self.assertEqual(w.observe(states), 0)                                          # drops already at G0: not an incident
        self.assertEqual(w.observe(states), 0)
        states["a"] = {"status": "running", "metrics": {"socket_drops": 501}}
        self.assertEqual(w.observe(states), 1)                                          # new drops
        self.assertEqual(w.observe({**states, "b": {"status": "stopped"}}), 2)          # b left running

    def test_legacy_core_live_to_non_live_counts(self):
        w = G.RealSourceWatcher()
        live = {"streams": [{"id": "x", "status": "running"}, {"id": "y", "status": "running"}, {"id": "z", "status": "reconnecting"}]}
        self.assertEqual(w.observe({}, live), 0)
        self.assertEqual(w.observe({}, live), 0)
        down = {"streams": [{"id": "x", "status": "running"}, {"id": "y", "status": "reconnecting"}, {"id": "z", "status": "running"}]}
        self.assertEqual(w.observe({}, down), 1)                                         # y went live -> non-live; z going the other way is fine
        self.assertEqual(w.observe({}, {"streams": []}), 0)                              # a missing stream is not 'non-live' (the list may be empty during a restart)

    def test_evicted_pods_already_present_at_g0_are_not_incidents(self):
        w = G.RealPodWatcher(clock=lambda: 0.0)
        old = pod("streaminsight-ingest", "old-evicted", phase="Failed", reason="Evicted")
        self.assertEqual(w.observe([old]), 0)
        self.assertEqual(w.observe([old]), 0)
        self.assertEqual(w.observe([old, pod("streaminsight-ingest", "new-evicted", phase="Failed", reason="Evicted")]), 1)


class StageBudget(unittest.TestCase):
    def test_a_stage_start_resets_the_hold_and_episode_budget_at_the_next_tick(self):
        c = [0.0]
        loop = G.GuardLoop(lambda: {"real_sources_bad": 1}, lambda d: None, lambda r: None, guard=Guard(clock=lambda: c[0]))
        self.assertEqual(loop.tick().state, "hold")                                        # episode 1
        loop.collect = lambda: {"real_sources_bad": 0}
        c[0] = 10
        loop.tick()
        loop.stage_started()
        loop.collect = lambda: {"real_sources_bad": 1}
        c[0] = 20
        self.assertEqual(loop.tick().state, "hold")                                        # episode 1 of the NEXT stage, not the second of the same one
        self.assertEqual(loop.guard.holds, 1)


    def test_holds_do_not_add_up_while_no_stage_runs(self):
        c, bad = [0.0], [1]
        loop = G.GuardLoop(lambda: {"real_sources_bad": bad[0]}, lambda d: None, lambda r: None, guard=Guard(clock=lambda: c[0]))
        for i in range(8):                                                               # idle bench: a breach, a clear, a breach ... (3 episodes would abort inside a stage)
            bad[0] = 1 - bad[0]
            c[0] += 200
            self.assertNotEqual(loop.tick().state, "abort")
        loop.stage_started()
        loop.stage_ended()
        loop.tick()
        self.assertFalse(loop.stage_active)

class L1Retry(unittest.TestCase):
    def test_l1_is_marked_done_only_after_it_succeeded_and_is_retried(self):
        calls, published = [], []

        def l1(reason):
            calls.append(reason)
            if len(calls) < 3:
                raise RuntimeError("apiserver unreachable")
        loop = G.GuardLoop(lambda: {"real_pod_incidents": 1}, published.append, l1, guard=Guard(clock=lambda: 0.0))
        for _ in range(4):
            loop.tick()
        self.assertEqual(len(calls), 3)                                                  # two failures, one success, then no more calls
        self.assertTrue(loop.l1_done)
        self.assertIn("apiserver unreachable", published[0]["l1_error"])
        self.assertNotIn("l1_error", published[2])


if __name__ == "__main__":
    unittest.main()
