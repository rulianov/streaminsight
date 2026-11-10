import json
import os
import tempfile
import unittest

from si_loadgen import collect as C


def node(ts, cpu, pods=None, **kw):
    return {"ts": ts, "kind": "node", "name": "", "data": {"ts": ts, "node_cpu_busy_pct_instant": cpu, "mem_available_gib": 40.0, "pods": pods or {}, **kw}}


def drv(ts, **e):
    return {"ts": ts, "kind": "driver", "name": "", "data": e}


class Summary(unittest.TestCase):
    def test_windows_and_per_step_figures_exclude_the_settle_time(self):
        rows = [drv(0, event="step.start", stage="D20", step=10), drv(1000, event="step.done", stage="D20", step=10)]
        for t in range(0, 1000, 10):
            cpu = 90.0 if t < 300 else 30.0                      # the ramp is inside the settle window and must not count
            rows.append(node(t, cpu, {"p1": {"cpu_usage_usec": t * 250_000, "memory_current": 200 + t, "sock": 5}}))
        out = C.summarize(rows)
        step = out["D20"][0]
        self.assertEqual(step["step"], 10)
        self.assertEqual(step["node_cpu_busy_pct_instant"]["max"], 30.0)
        self.assertAlmostEqual(step["pod_cpu_cores"]["p50"], 0.25, places=3)
        self.assertEqual(step["pods_measured"], 1)
        self.assertEqual(step["pod_sock_p99"], 5)

    def test_unfinished_steps_are_not_reported(self):
        rows = [drv(0, event="step.start", stage="P", step=25)]
        self.assertEqual(C.summarize(rows), {})

    def test_percentile_and_slope(self):
        self.assertEqual(C.percentile([1, 2, 3, 4], 0.5), 2)
        self.assertEqual(C.percentile([], 0.5), None)
        self.assertAlmostEqual(C.memory_slope_mb_per_pod([(0, 1000), (50, 1600), (100, 2200)]), 12.0)
        self.assertAlmostEqual(C.memory_slope_mb_per_pod([(0, 1000), (100, 2200)], bench_rss_per_pod_mb=2.0), 10.0)
        self.assertIsNone(C.memory_slope_mb_per_pod([(5, 1)]))

    def test_keep_families_and_jsonl_writer(self):
        text = 'apiserver_request_total{verb="GET",code="200"} 5\ngo_gc_duration_seconds 1\nsi_api_writes_total{resource="pods"} 3\n'
        kept = C.keep_families(text)
        self.assertEqual([k[0] for k in kept], ["apiserver_request_total", "si_api_writes_total"])
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        w = C.JsonlWriter(f"{d.name}/sub/x.jsonl", clock=lambda: 5.0)
        w.write("scrape", kept, "operator")
        w.close()
        rows = list(C.read_jsonl(f"{d.name}/sub/x.jsonl"))
        self.assertEqual(rows[0]["name"], "operator")
        self.assertEqual(rows[0]["ts"], 5.0)


if __name__ == "__main__":
    unittest.main()
