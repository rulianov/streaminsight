import json
import os
import subprocess
import sys
import tempfile
import unittest

from . import gates as G

HERE = os.path.dirname(os.path.abspath(__file__))


def fails(checks):
    return [t for ok, t in checks if not ok]


class Gates(unittest.TestCase):
    def test_g2(self):
        self.assertEqual(fails(G.g2_overhead({"mem_slope_mb_per_pod": 20, "cpu_increase_pct_at_h": 2.0, "pods_at_h": 119, "shim_pss_mb_per_pod": 3})), [])
        self.assertTrue(fails(G.g2_overhead({"mem_slope_mb_per_pod": 26, "cpu_increase_pct_at_h": 1, "pods_at_h": 119, "shim_pss_mb_per_pod": 3})))
        bad = fails(G.g2_overhead({"mem_slope_mb_per_pod": 20, "cpu_increase_pct_at_h": 3.0, "pods_at_h": 50, "shim_pss_mb_per_pod": 3}))       # 3 % at 50 -> 14 % at 235
        self.assertTrue(any("scaled to 235" in t for t in bad))
        self.assertTrue(any("not measured" in t for t in fails(G.g2_overhead({}))))

    def good_g3(self, **kw):
        d = {"mbps": 20, "socket_drops": 0, "cc_errors": 3, "generator_cc_errors": 3, "lag_p99_ms": 12, "pod_cpu_cores_p50": 0.34, "pacer_cpu_cores": 0.08, "pod_memory_current_p95": G.model_mem_bytes(20) * 1.05,
             "hours": 2.0, "sock_p99": 1000}
        d.update(kw)
        return d

    def test_g3(self):
        self.assertEqual(fails(G.g3_density(self.good_g3())), [])
        self.assertTrue(fails(G.g3_density(self.good_g3(socket_drops=1))))
        self.assertTrue(fails(G.g3_density(self.good_g3(cc_errors=4))))                    # one CC error the generator did not produce
        self.assertTrue(fails(G.g3_density(self.good_g3(lag_p99_ms=50))))
        self.assertTrue(fails(G.g3_density(self.good_g3(pod_cpu_cores_p50=0.40))))         # 0.40 - 0.08 pacer = 0.32 against the model 0.255 +- 20 %
        self.assertTrue(any("pacer CPU not measured" in t for t in fails(G.g3_density({k: v for k, v in self.good_g3().items() if k != "pacer_cpu_cores"}))))
        self.assertTrue(fails(G.g3_density(self.good_g3(pod_memory_current_p95=G.model_mem_bytes(20) * 1.3))))
        self.assertTrue(fails(G.g3_density(self.good_g3(hours=0.5))))
        self.assertTrue(any("not measured" in t for t in fails(G.g3_density({"mbps": 20}))))

    def test_model_numbers_match_the_design(self):
        self.assertAlmostEqual(G.model_cpu_cores(20), 0.255)
        self.assertAlmostEqual(G.model_mem_bytes(20) / G.MiB, 75 + 10 + 1.06 * (20e6 / 8 * 60) / G.MiB)

    def test_g4_step0_gates_the_rest(self):
        ok_step0 = {"igmp_only_on_dummy": True, "phys_tx_delta_pct": 0.3, "probe_running": True}
        out = G.g4_multicast({"step0": ok_step0, "runs": [{"name": "50-any", "socket_drops": 0}], "softirq_core_per_50_any": 0.30, "softirq_core_per_50_group": 0.10})
        self.assertEqual(fails(out), [])
        self.assertTrue(any("bindGroupAddress default: YES" in t for _, t in out))
        out = G.g4_multicast({"step0": ok_step0, "softirq_core_per_50_any": 0.15, "softirq_core_per_50_group": 0.10})
        self.assertTrue(any("bindGroupAddress default: no" in t for _, t in out))
        leak = G.g4_multicast({"step0": {**ok_step0, "phys_tx_delta_pct": 8.0}, "runs": [{"name": "x", "socket_drops": 0}]})
        self.assertTrue(any("ABORT" in t for t in fails(leak)))
        self.assertEqual(len(leak), 4)                                                      # nothing is evaluated after a failed step 0
        self.assertTrue(fails(G.g4_multicast({})))

    def test_g5(self):
        steps = {str(n): {"socket_drops": 0, "cc_errors_not_generator": 0} for n in (10, 50, 100)}
        self.assertEqual(fails(G.g5_srt({"steps": steps, "delta_cpu_cores_per_pod": 0.1, "delta_rss_mb_per_pod": 5})), [])
        steps["50"]["socket_drops"] = 2
        self.assertTrue(fails(G.g5_srt({"steps": steps, "delta_cpu_cores_per_pod": 0.1, "delta_rss_mb_per_pod": 5})))

    def test_g6(self):
        good = {"time_to_running_s": 200, "api_mutating_p99_s": 0.4, "k3s_cpu_p95_cores": 3.0, "reconcile_p99_s": 1.0, "edit_to_action_p99_s": 2.0,
                "failover": {"takeover_s": 12, "pod_deletions": 0}, "status_writes_per_cr_30min": 0.4}
        self.assertEqual(fails(G.g6_control_plane(good)), [])
        for key, value in (("time_to_running_s", 301), ("api_mutating_p99_s", 1.0), ("k3s_cpu_p95_cores", 4.0), ("reconcile_p99_s", 5.0), ("edit_to_action_p99_s", 6)):
            self.assertTrue(fails(G.g6_control_plane({**good, key: value})), key)
        self.assertTrue(fails(G.g6_control_plane({**good, "failover": {"takeover_s": 25, "pod_deletions": 0}})))
        self.assertTrue(fails(G.g6_control_plane({**good, "failover": {"takeover_s": 5, "pod_deletions": 2}})))
        out = G.g6_control_plane({**good, "reconcile_p99_s": 7})
        self.assertTrue(any("Go controller-runtime" in t for _, t in out))

    def test_g7(self):
        c3 = {"rollout_minutes": 20, "max_gap_s": 3, "rollback_minutes": 18}
        r = {"completed": True, "rollback_completed": True, "max_telemetry_gap_s": 4, "container_restarts": 0, "max_percent_mid_replacement": 5.0}
        self.assertEqual(fails(G.g7_rollout({"c3": c3, "real": r})), [])
        self.assertTrue(fails(G.g7_rollout({"c3": {**c3, "rollout_minutes": 31}})))
        self.assertTrue(fails(G.g7_rollout({"real": {**r, "container_restarts": 1}})))
        self.assertTrue(fails(G.g7_rollout({"real": {**r, "max_percent_mid_replacement": 6}})))
        self.assertTrue(fails(G.g7_rollout({})))

    def test_g8(self):
        good = {"writer_lag_p99_s": 1.2, "writer_lag_max_s": 3, "rows_expected": 3_600_000, "rows_stored": 3_600_000, "bytes_per_message": 1250, "kv_puts_per_s": 1000}
        out = G.g8_telemetry(good)
        self.assertEqual(fails(out), [])
        self.assertTrue(any("retention" in t and "14." in t for _, t in out))              # 2 GiB / (1250 B x 2000/s) = 14.3 min, the design's number
        self.assertTrue(fails(G.g8_telemetry({**good, "rows_stored": 3_599_999})))
        self.assertTrue(fails(G.g8_telemetry({**good, "writer_lag_max_s": 5})))

    def test_g9_verdict_rule(self):
        base = {"steps": {"2000": {"list_p99_s": 0.2}, "5000": {"list_p99_s": 0.4, "k3s_cpu_delta_cores": 0.3, "hs_rss_mib": 200}}}
        out = G.g9_health_d2(base)
        self.assertTrue(any("acceptable" in t for _, t in out))
        for key, value in (("k3s_cpu_delta_cores", 1.5), ("list_p99_s", 1.2), ("hs_rss_mib", 401)):
            d = {"steps": {"2000": {"list_p99_s": 0.2}, "5000": {**base["steps"]["5000"], key: value}}}
            self.assertTrue(any("switch to watch informers" in t for _, t in G.g9_health_d2(d)), key)
        self.assertTrue(fails(G.g9_health_d2({})))

    def test_g10(self):
        rel = {"cap": 3, "peak_per_pod": 3, "requests": 1000, "concurrency": 40, "hung": 0, "max_503_s": 5.4, "pool_timeout_s": 5, "idle_returns_to_min": True}
        good = {"releases": {"alarm-service": rel, "metrics-service": {**rel}}, "writer_lag_during_burst_s": 2.0, "server_total_peak": 40}
        self.assertEqual(fails(G.g10_pg_caps(good)), [])
        over = {"releases": {"alarm-service": {**rel, "peak_per_pod": 4}, "metrics-service": rel}, "writer_lag_during_burst_s": 2.0, "server_total_peak": 40}
        self.assertTrue(fails(G.g10_pg_caps(over)))
        self.assertTrue(fails(G.g10_pg_caps({**good, "server_total_peak": 65})))
        self.assertTrue(fails(G.g10_pg_caps({**good, "releases": {"alarm-service": {**rel, "hung": 1}, "metrics-service": rel}})))

    def test_g11_g12_g13(self):
        out = G.g11_disk({"samples_1s_bytes_per_source_hour": 1000, "nats_bytes_per_source_hour": 4000, "plan": {"samples_1s_bytes_per_source_hour": 1100, "nats_bytes_per_source_hour": 2000}})
        self.assertEqual(fails(out), [])
        self.assertTrue(any("plan stands" in t for _, t in out))
        self.assertTrue(any("UPDATE the plan" in t for _, t in out))
        g12 = {"real_source_aborts": 0, "non_bench_restarts": 0, "non_bench_ooms": 0, "non_bench_evictions": 0, "real_kv_unexplained_gaps": 0, "shared_nats_delta_mib": 2,
               "c14_ids_in_real_tables": 0, "notifier_delivery_rows": 0, "production_contacted": False}
        self.assertEqual(fails(G.g12_no_impact(g12)), [])
        self.assertTrue(fails(G.g12_no_impact({**g12, "non_bench_ooms": 1})))
        self.assertTrue(fails(G.g12_no_impact({**g12, "production_contacted": None})))
        g13 = {"bench_objects_outside_namespaces": 0, "schemas_left": [], "bench_nats_gone": True, "pods_delta": 0, "mem_available_delta_gib": 0.5, "rootfs_delta_gb": 1}
        self.assertEqual(fails(G.g13_teardown(g13)), [])
        self.assertTrue(fails(G.g13_teardown({**g13, "schemas_left": ["hs14scratch"]})))
        self.assertTrue(fails(G.g13_teardown({**g13, "level3_done": True, "l3_left": ["si-bench0"], "node_count": 1})))

    def test_cli_exit_codes_and_output(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"mem_slope_mb_per_pod": 30}, f)
        self.addCleanup(os.unlink, f.name)
        r = subprocess.run([sys.executable, os.path.join(HERE, "gates.py"), "G2", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: G2 memory per pod 30 MB <= 25", r.stdout)
        self.assertEqual(subprocess.run([sys.executable, os.path.join(HERE, "gates.py"), "G99", f.name], capture_output=True).returncode, 2)


if __name__ == "__main__":
    unittest.main()
