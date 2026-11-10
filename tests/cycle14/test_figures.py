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

    def test_manual_gates_exit_2_never_a_silent_pass(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write("")
        self.addCleanup(os.unlink, f.name)
        for g in ("G7", "G8", "G9", "G11"):
            r = subprocess.run([sys.executable, os.path.join(HERE, "figures.py"), g, f.name], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, g)
        # and with no data the extracted gates fail "not measured" instead of passing
        r = subprocess.run([sys.executable, os.path.join(HERE, "figures.py"), "G3", f.name, "--stage", "D20"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(any(not ok for ok, _ in G.g3_density(json.loads(r.stdout))))


if __name__ == "__main__":
    unittest.main()
