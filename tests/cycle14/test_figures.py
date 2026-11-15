import json
import os
import subprocess
import sys
import tempfile
import unittest

from . import figures as F, gates as G

HERE = os.path.dirname(os.path.abspath(__file__))


def node(ts, cpu=30.0, mem_avail=40.0, k3s=1.0, pods=None):
    return {"ts": ts, "kind": "node", "name": "", "data": {"ts": ts, "node_cpu_busy_pct_instant": cpu, "mem_available_gib": mem_avail, "mem_total_gib": 64.0, "k3s_cpu_cores": k3s, "pods": pods or {}}}


def drv(ts, **e):
    return {"ts": ts, "kind": "driver", "name": "", "data": e}


class Figures(unittest.TestCase):
    def test_g2_slope_from_stage_p_steps(self):
        rows = []
        t = 0
        for step, avail in ((0, 40.0), (50, 40.0 - 50 * 15 / 1024), (100, 40.0 - 100 * 15 / 1024)):         # 15 MB per pod
            rows.append(drv(t, event="step.start", stage="P", step=step))
            for s in range(5, 900, 30):
                rows.append(node(t + s, mem_avail=avail, k3s=1.0 + step * 0.01))
            t += 1000
            rows.append(drv(t, event="step.done", stage="P", step=step))
        out = F.g2(rows)
        self.assertAlmostEqual(out["mem_slope_mb_per_pod"], 15.0, delta=0.1)
        self.assertEqual(out["pods_at_h"], 100)
        self.assertAlmostEqual(out["cpu_increase_pct_at_h"], 1.0 / 88 * 100, places=3)

    def test_g3_reads_drops_cc_lag_and_the_model_figures_of_the_top_step(self):
        rows = [drv(0, event="step.start", stage="D20", step=10), drv(8000, event="step.done", stage="D20", step=10)]
        for t in range(0, 8000, 15):
            rows.append(node(t, pods={"p1": {"cpu_usage_usec": t * 255_000, "memory_current": 250 * 2**20, "sock": 10}}))
            rows.append({"ts": t, "kind": "probes", "name": "", "data": {"c14-d20-0000": {"socket_drops_total": 0, "cc_errors": 0, "receiver_lag_ms": 5.0 + (t % 7), "status": "running"}}})
        out = F.g3(rows, "D20")
        self.assertEqual((out["socket_drops"], out["cc_errors"], out["mbps"]), (0, 0, 20))
        self.assertAlmostEqual(out["pod_cpu_cores_p50"], 0.255, places=3)
        self.assertLess(out["lag_p99_ms"], 15)
        self.assertGreater(out["hours"], 2.0)

    def test_gates_with_no_data_fail_not_measured_instead_of_passing(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write("")
        self.addCleanup(os.unlink, f.name)
        for g in ("G7", "G8", "G9", "G11", "G12"):
            r = subprocess.run([sys.executable, os.path.join(HERE, "figures.py"), g, f.name], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, g + r.stderr)
            fn = {"G7": G.g7_rollout, "G8": G.g8_telemetry, "G9": G.g9_health_d2, "G11": G.g11_disk, "G12": G.g12_no_impact}[g]
            self.assertTrue(any(not ok for ok, _ in fn(json.loads(r.stdout))), g)
        r = subprocess.run([sys.executable, os.path.join(HERE, "figures.py"), "G3", f.name, "--stage", "D20"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(any(not ok for ok, _ in G.g3_density(json.loads(r.stdout))))


def scrape(ts, name, series):
    return {"ts": ts, "kind": "scrape", "name": name, "data": [[n, l, v] for n, l, v in series]}


def hist_series(metric, counts, **labels):
    """Cumulative histogram series: counts = {le: cumulative}."""
    return [(metric + "_bucket", {**labels, "le": str(le)}, c) for le, c in counts.items()]


def gap(ts, mx):
    return {"ts": ts, "kind": "gaps", "name": "", "data": {"max_gap_s": mx, "sources": 1000}}


class G7Figures(unittest.TestCase):
    def rows(self, stage="C3", roll_s=600, back_s=700, gap_s=2.5, peak=50, sources=1000):
        rows = [drv(0, event="step.start", stage=stage, step=1000), drv(100, event="rollout.start", stage=stage), drv(100 + roll_s, event="rollout.done", stage=stage, seconds=roll_s),
                drv(200 + roll_s, event="rollback.start", stage=stage), drv(200 + roll_s + back_s, event="rollback.done", stage=stage, seconds=back_s),
                drv(300 + roll_s + back_s, event="step.done", stage=stage, step=1000)]
        end = 200 + roll_s + back_s
        rows += [gap(150, 0.4), gap(400, gap_s), gap(end + 5, 1.0), gap(end + 500, 99.0)]               # the 99 s is after the window: not counted
        rows.append(scrape(end + 15, "operator", [("si_rollout_in_flight_peak", {}, peak), ("si_rollout_sources", {}, sources)]))
        return rows

    def test_c3_figures_feed_the_gate_and_pass(self):
        out = F.g7(self.rows())
        c3 = out["c3"]
        self.assertAlmostEqual(c3["rollout_minutes"], 10.0)
        self.assertAlmostEqual(c3["rollback_minutes"], 700 / 60)
        self.assertEqual(c3["max_gap_s"], 2.5)
        self.assertAlmostEqual(c3["max_percent_mid_replacement"], 5.0)
        self.assertTrue(all(ok for ok, _ in G.g7_rollout(out)))

    def test_slow_rollout_or_big_gap_fails(self):
        self.assertTrue(any(not ok for ok, _ in G.g7_rollout(F.g7(self.rows(roll_s=2000)))))
        self.assertTrue(any(not ok for ok, _ in G.g7_rollout(F.g7(self.rows(gap_s=7.0)))))

    def test_real_stage_uses_the_merge_for_restarts_and_the_peak_percent(self):
        rows = self.rows(stage="R", peak=5, sources=100)
        out = F.g7(rows, {"r_container_restarts": 0})
        self.assertNotIn("c3", out)
        self.assertEqual(out["real"]["container_restarts"], 0)
        self.assertTrue(all(ok for ok, _ in G.g7_rollout(out)))
        self.assertTrue(any(not ok for ok, _ in G.g7_rollout(F.g7(rows))))                     # restarts not measured -> FAIL
        bad = F.g7(self.rows(stage="R", peak=9, sources=100), {"r_container_restarts": 0})
        self.assertTrue(any(not ok for ok, _ in G.g7_rollout(bad)))                            # 9 % mid-replacement

    def test_restarts_come_from_the_drivers_event_before_the_merge(self):
        rows = self.rows(stage="R", peak=5, sources=100) + [drv(5000, event="restarts", stage="R", total=2)]
        self.assertEqual(F.g7(rows, {"r_container_restarts": 0})["real"]["container_restarts"], 2)
        self.assertTrue(any(not ok for ok, _ in G.g7_rollout(F.g7(rows))))

    def test_an_unfinished_rollout_is_not_complete(self):
        rows = [drv(0, event="rollout.start", stage="R"), gap(10, 1.0)]
        self.assertFalse(F.g7(rows)["real"]["completed"])


class G8G11Figures(unittest.TestCase):
    def rows(self, stored=None, lag_ok=True):
        lo, hi = 1000.0, 2800.0
        b = {0.5: 100, 1: 100, 5: 100, float("inf"): 100}
        late = {0.5: 100 + 1000, 1: 100 + 1990, 5: 100 + 2000, float("inf"): 100 + 2000 + (0 if lag_ok else 50)}
        rows = [scrape(lo - 1, "metricswriter", hist_series("metrics_writer_lag_seconds", b) + [("metrics_writer_rows_total", {"table": "samples_1s"}, 10.0)]),
                scrape(hi - 1, "metricswriter", hist_series("metrics_writer_lag_seconds", late) + [("metrics_writer_lag_seconds_max", {}, 1.8), ("metrics_writer_rows_total", {"table": "samples_1s"}, 10.0 + 3_600_000)]),
                {"ts": lo - 1, "kind": "scrape", "name": "natsBenchJsz", "data": {"account_details": [{"stream_detail": [{"name": "TELEMETRY", "state": {"messages": 10, "bytes": 5000, "last_seq": 10}},
                                                                                                                       {"name": "KV_SOURCE_STATE_SHADOW", "state": {"messages": 5, "bytes": 1, "last_seq": 100}}]}]}},
                {"ts": hi - 1, "kind": "scrape", "name": "natsBenchJsz", "data": {"account_details": [{"stream_detail": [{"name": "TELEMETRY", "state": {"messages": 600000, "bytes": 300_000_000, "last_seq": 3_600_010}},
                                                                                                                       {"name": "KV_SOURCE_STATE_SHADOW", "state": {"messages": 5, "bytes": 1, "last_seq": 100 + 900}}]}]}}]
        return rows

    def merge(self, **kw):
        return {"window": [1000.0, 2800.0], "sources": 2000, "seconds": 1800, **kw}

    def test_g8_lag_rows_bytes_and_kv_rate(self):
        out = F.g8(self.rows(), self.merge())
        self.assertLess(out["writer_lag_p99_s"], 5)
        self.assertEqual(out["writer_lag_max_s"], 1.8)
        self.assertEqual((out["rows_stored"], out["rows_expected"]), (3_600_000, 3_600_000))
        self.assertAlmostEqual(out["bytes_per_message"], 500.0)
        self.assertAlmostEqual(out["kv_puts_per_s"], 900 / 1800)
        self.assertTrue(all(ok for ok, _ in G.g8_telemetry(out)))

    def test_g8_missing_rows_fail_and_the_count_from_the_database_wins(self):
        out = F.g8(self.rows(), self.merge(rows_stored=3_599_990))
        self.assertTrue(any(not ok and "lost rows" in t for ok, t in G.g8_telemetry(out)))
        self.assertEqual(F.g8([], {}), {})

    def test_g11_bytes_per_source_hour_against_the_plan(self):
        out = F.g11(self.rows(), self.merge(samples_1s_bytes=1_080_000_000 * 2000 / 2000 * 0.5 * 2))
        self.assertAlmostEqual(out["samples_1s_bytes_per_source_hour"], 1_080_000_000 / 2000 / 0.5)
        self.assertAlmostEqual(out["nats_bytes_per_source_hour"], 500.0 * 3_600_000 / 2000 / 0.5)
        lines = [t for ok, t in G.g11_disk(out)]
        self.assertTrue(all("not measured" not in t for t in lines))
        self.assertTrue(any("UPDATE" in t or "plan stands" in t for t in lines))


class G9Figures(unittest.TestCase):
    def rows(self):
        rows = []
        for step, t0, bytes_ in ((2000, 0, 2e6), (5000, 3000, 5e6)):
            rows += [drv(t0, event="step.start", stage="C4", step=step), drv(t0 + 1500, event="hs.scale", stage="C4", replicas=3), drv(t0 + 2700, event="hs.scale", stage="C4", replicas=0),
                     drv(t0 + 2700, event="step.done", stage="C4", step=step)]
            for t in range(t0 + 1380, t0 + 1500, 15):
                rows.append(node(t, k3s=1.0, pods={}))
            for t in range(t0 + 1650, t0 + 2700, 15):
                rows.append(node(t, k3s=1.0 + step / 5000 * 0.6, pods={"c14-hs-abc": {"anon": 150 * 2**20, "memory_current": 200 * 2**20, "cpu_usage_usec": (t - t0) * 120_000}}))
            lab = {"verb": "LIST", "resource": "pods"}
            rows.append(scrape(t0 + 1500, "apiserver", hist_series("apiserver_request_duration_seconds", {0.1: 0, 0.5: 0, 1: 0, float("inf"): 0}, **lab)
                               + [("apiserver_response_sizes_sum", lab, 0.0), ("apiserver_response_sizes_count", lab, 0.0)]))
            rows.append(scrape(t0 + 2700, "apiserver", hist_series("apiserver_request_duration_seconds", {0.1: 90, 0.5: 100, 1: 100, float("inf"): 100}, **lab)
                               + [("apiserver_response_sizes_sum", lab, bytes_ * 100), ("apiserver_response_sizes_count", lab, 100.0)]))
        return rows

    def test_steps_carry_list_latency_bytes_cpu_delta_and_hs_memory(self):
        out = F.g9(self.rows())
        s2, s5 = out["steps"]["2000"], out["steps"]["5000"]
        self.assertEqual(s5["list_p99_s"], 0.5)
        self.assertAlmostEqual(s5["response_bytes_mean"], 5e6)
        self.assertAlmostEqual(s5["k3s_cpu_delta_cores"], 0.6)
        self.assertAlmostEqual(s2["k3s_cpu_delta_cores"], 0.24)
        self.assertAlmostEqual(s5["hs_rss_mib"], 150.0)
        self.assertAlmostEqual(s5["hs_cpu_cores_per_pod"], 0.12, places=2)
        res = G.g9_health_d2(out)
        self.assertTrue(all(ok for ok, _ in res), res)
        self.assertTrue(any("acceptable" in t for _, t in res))

    def test_a_step_without_the_scale_event_is_not_reported(self):
        rows = [r for r in self.rows() if not (r["kind"] == "driver" and r["data"].get("event") == "hs.scale")]
        self.assertEqual(F.g9(rows), {"steps": {}})


class G12Figures(unittest.TestCase):
    def test_only_real_source_causes_count_and_the_merge_fills_the_rest(self):
        rows = [{"ts": 1, "kind": "guard", "name": "", "data": {"state": "run", "reasons": []}},
                {"ts": 2, "kind": "guard", "name": "", "data": {"state": "abort", "reasons": ["pods: pods_nonterminal=229 > abort 228"]}},
                {"ts": 3, "kind": "guard", "name": "", "data": {"state": "abort", "reasons": ["real_sources: real_sources_bad=1 > abort 0"]}}]
        out = F.g12(rows, {"non_bench_restarts": 0, "non_bench_ooms": 0, "non_bench_evictions": 0, "real_kv_unexplained_gaps": 0, "shared_nats_delta_mib": 1.0,
                           "c14_ids_in_real_tables": 0, "notifier_delivery_rows": 0, "production_contacted": False})
        self.assertEqual((out["real_source_aborts"], out["aborts_total"]), (1, 2))
        self.assertTrue(any(not ok for ok, _ in G.g12_no_impact(out)))
        rows.pop()
        out = F.g12(rows, {"non_bench_restarts": 0, "non_bench_ooms": 0, "non_bench_evictions": 0, "real_kv_unexplained_gaps": 0, "shared_nats_delta_mib": 1.0,
                           "c14_ids_in_real_tables": 0, "notifier_delivery_rows": 0, "production_contacted": False})
        self.assertTrue(all(ok for ok, _ in G.g12_no_impact(out)))

    def test_no_guard_rows_means_not_measured(self):
        self.assertNotIn("real_source_aborts", F.g12([], {}))


class G4Figures(unittest.TestCase):
    def rows(self, any_cost=0.30, group_cost=0.10, drops=0):
        rows = []
        for t in range(0, 100, 5):
            rows.append({"ts": t, "kind": "node", "name": "", "data": {"softirq_cores": 0.2, "udp_in_datagrams": t * 1000}})        # baseline 0..100
        runs = []
        t0 = 200
        for i, (sockets, bind) in enumerate(((50, "any"), (50, "group"), (100, "any"), (100, "group")), 1):
            per50 = any_cost if bind == "any" else group_cost
            for t in range(t0, t0 + 700, 5):
                rows.append({"ts": t, "kind": "node", "name": "", "data": {"softirq_cores": 0.2 + per50 * sockets / 50, "udp_in_datagrams": t * 3000}})
            rows.append({"ts": t0 + 700, "kind": "probes", "name": "", "data": {f"c14-m{i}-{n:03d}": {"socket_drops_total": drops if n == 1 else 0} for n in range(1, sockets + 1)}})
            runs.append({"run": i, "name": f"m{i}-{bind}-{sockets}", "sockets": sockets, "bind": bind, "distinct_ports": False, "start": t0, "end": t0 + 700})
            t0 += 800
        return rows, {"baseline": [0, 100], "runs": runs}

    def test_cost_per_50_sockets_any_versus_group_and_drops_per_run(self):
        rows, doc = self.rows()
        out = F.g4(rows, doc, {"step0": {"igmp_only_on_dummy": True, "phys_tx_delta_pct": 0.1, "probe_running": True}})
        self.assertAlmostEqual(out["softirq_core_per_50_any"], 0.30, places=3)
        self.assertAlmostEqual(out["softirq_core_per_50_group"], 0.10, places=3)
        self.assertEqual([r["socket_drops"] for r in out["runs"]], [0, 0, 0, 0])
        self.assertGreater(out["runs"][0]["pps"], 0)
        res = G.g4_multicast(out)
        self.assertTrue(all(ok for ok, _ in res), res)
        self.assertTrue(any("bindGroupAddress default: YES" in t for _, t in res))               # 0.20 core per 50 more than group > 0.10

    def test_each_run_uses_its_own_baseline_when_it_has_one(self):
        rows, doc = self.rows()
        for r in doc["runs"]:
            r["baseline"] = [r["start"] - 100, r["start"] - 10]
            for t in range(r["start"] - 100, r["start"] - 10, 5):                     # the sender alone costs 0.15 core here
                rows.append({"ts": t, "kind": "node", "name": "", "data": {"softirq_cores": 0.15}})
        rows.sort(key=lambda x: x["ts"])
        out = F.g4(rows, doc, {})
        self.assertAlmostEqual(out["runs"][0]["softirq_cores_net"], 0.2 + 0.30 - 0.15, places=2)           # the run's own baseline (0.15), not the global one (0.2)

    def test_a_drop_in_one_run_fails_and_a_missing_probe_row_is_not_zero(self):
        rows, doc = self.rows(drops=3)
        out = F.g4(rows, doc, {"step0": {"igmp_only_on_dummy": True, "phys_tx_delta_pct": 0.0, "probe_running": True}})
        self.assertTrue(any(not ok for ok, _ in G.g4_multicast(out)))
        rows2 = [r for r in rows if r["kind"] != "probes"]
        out2 = F.g4(rows2, doc, {})
        self.assertTrue(all("socket_drops" not in r for r in out2["runs"]))
        self.assertTrue(any(not ok for ok, _ in G.g4_multicast({**out2, "step0": {"igmp_only_on_dummy": True, "phys_tx_delta_pct": 0.0, "probe_running": True}})))

class HistBaseline(unittest.TestCase):
    def test_first_scrape_just_after_window_start_is_the_baseline(self):
        m = "writer_lag_seconds"
        rows = [scrape(100.2, "w", hist_series(m, {1: 0, 5: 0, float("inf"): 0})), scrape(160, "w", hist_series(m, {1: 100, 5: 100, float("inf"): 100}))]
        self.assertIsNotNone(F.hist(rows, "w", m, 100.0, 170.0))
        self.assertIsNone(F.hist(rows, "w", m, 10.0, 170.0))                                           # a scrape far after the start is not a baseline


if __name__ == "__main__":
    unittest.main()
