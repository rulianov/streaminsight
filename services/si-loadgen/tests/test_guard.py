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


if __name__ == "__main__":
    unittest.main()
