import unittest

from si_loadgen.thresholds import DEFAULT_RULES, Guard, at_baseline


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def guard(**kw):
    c = Clock()
    return c, Guard(clock=c, **kw)


OK = {"node_cpu_busy_pct": 40, "mem_available_gib": 40, "pods_nonterminal": 150, "real_pod_incidents": 0, "real_sources_bad": 0, "rootfs_free_gb": 80,
      "rootfs_free_pct": 60, "api_mutating_p99_s": 0.1, "pg_backends": 30}


class Rules(unittest.TestCase):
    def test_baseline_run_is_ok_and_unmeasured_keys_are_listed(self):
        c, g = guard()
        d = g.evaluate(OK)
        self.assertEqual(d.state, "run")
        self.assertIn("psi_cpu_some_avg10", d.unmeasured)

    def test_every_documented_threshold_pair_is_in_the_table(self):
        pairs = {r.name: (r.hold, r.abort) for r in DEFAULT_RULES}
        self.assertEqual(pairs["node_cpu"], (75, 85))
        self.assertEqual(pairs["mem_available"], (12, 8))
        self.assertEqual(pairs["pods"], (222, 228))
        self.assertEqual(pairs["pg_backends"], (65, 80))
        self.assertEqual(pairs["api_mut_p99"], (1.0, 3.0))
        self.assertEqual(pairs["k3s_cpu"], (6, 12))
        self.assertEqual(pairs["rootfs_free_gb"], (30, 22))
        self.assertEqual(pairs["bench_nats"], (75, 90))

    def test_cpu_abort_needs_30_s_sustained(self):
        c, g = guard()
        s = {**OK, "node_cpu_busy_pct": 90}
        self.assertEqual(g.evaluate(s).state, "hold")                  # above abort but inside the sustain window: hold
        c.t = 29
        self.assertEqual(g.evaluate(s).state, "hold")
        c.t = 30
        d = g.evaluate(s)
        self.assertEqual(d.state, "abort")
        self.assertIn("node_cpu", d.reasons[0])

    def test_a_cpu_spike_that_clears_never_aborts(self):
        c, g = guard()
        g.evaluate({**OK, "node_cpu_busy_pct": 90})
        c.t = 20
        g.evaluate({**OK, "node_cpu_busy_pct": 50})
        c.t = 45
        self.assertEqual(g.evaluate({**OK, "node_cpu_busy_pct": 90}).state, "hold")

    def test_memory_low_direction(self):
        c, g = guard()
        self.assertEqual(g.evaluate({**OK, "mem_available_gib": 11}).state, "hold")
        c.t = 1
        self.assertEqual(g.evaluate({**OK, "mem_available_gib": 7.9}).state, "abort")

    def test_real_pod_incident_aborts_at_once(self):
        c, g = guard()
        d = g.evaluate({**OK, "real_pod_incidents": 1})
        self.assertEqual(d.state, "abort")

    def test_real_source_hold_then_abort_after_30_s(self):
        c, g = guard()
        self.assertEqual(g.evaluate({**OK, "real_sources_bad": 1}).state, "hold")
        c.t = 31
        self.assertEqual(g.evaluate({**OK, "real_sources_bad": 1}).state, "abort")

    def test_hold_resumes_after_two_clear_minutes(self):
        c, g = guard()
        self.assertEqual(g.evaluate({**OK, "pods_nonterminal": 223}).state, "hold")
        c.t = 10
        self.assertEqual(g.evaluate(OK).state, "hold")
        c.t = 129
        self.assertEqual(g.evaluate(OK).state, "hold")
        c.t = 131
        self.assertEqual(g.evaluate(OK).state, "run")

    def test_third_hold_in_a_stage_is_an_abort_and_a_new_stage_resets_the_budget(self):
        c, g = guard(resume_clear_s=1)
        for i in range(2):
            c.t += 10
            self.assertEqual(g.evaluate({**OK, "pods_nonterminal": 223}).state, "hold")
            c.t += 5
            g.evaluate(OK)
            c.t += 2
            self.assertEqual(g.evaluate(OK).state, "run")
        c.t += 10
        d = g.evaluate({**OK, "pods_nonterminal": 223})
        self.assertEqual(d.state, "abort")
        self.assertIn("third HOLD", d.reasons[0])
        g.stage_start()
        self.assertEqual(g.state, "abort")                              # an abort is never cleared by a new stage
        c2, g2 = guard(resume_clear_s=1)
        g2.evaluate({**OK, "pods_nonterminal": 223})
        g2.stage_start()
        self.assertEqual((g2.state, g2.holds), ("run", 0))

    def test_a5_raises_only_the_pod_ceiling(self):
        c, g = guard(a5=True)
        self.assertEqual(g.evaluate({**OK, "pods_nonterminal": 230}).state, "run")
        self.assertEqual(g.evaluate({**OK, "pods_nonterminal": 233}).state, "hold")
        c.t = 1
        self.assertEqual(g.evaluate({**OK, "pods_nonterminal": 236}).state, "abort")

    def test_abort_is_sticky_and_baseline_check(self):
        c, g = guard()
        g.evaluate({**OK, "real_pod_incidents": 2})
        self.assertEqual(g.evaluate(OK).state, "abort")
        base = {"node_cpu_busy_pct": 30, "mem_available_gib": 40, "pods_nonterminal": 100}
        self.assertTrue(at_baseline({"node_cpu_busy_pct": 32, "mem_available_gib": 39, "pods_nonterminal": 106}, base, pods_extra=6))
        self.assertFalse(at_baseline({"node_cpu_busy_pct": 32, "mem_available_gib": 35, "pods_nonterminal": 100}, base))
        self.assertFalse(at_baseline({"node_cpu_busy_pct": 32}, base))


if __name__ == "__main__":
    unittest.main()
