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
      "rootfs_free_pct": 60, "api_mutating_p99_s": 0.1, "pg_backends": 30, "softirq_max_cpu_pct": 5, "udp_errors_over_baseline": 0, "shared_nats_growth_mib": 0,
      "shared_nats_reserved_mib": 2000, "bench_nats_pct": 10, "api_errors_60s": 0, "readyz_failures_30s": 0, "nodeprobe_age_s": 1}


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

    def test_pod_thresholds_are_inclusive(self):
        """design 7: HOLD at >= 222, ABORT at >= 228 (>= 232 / >= 236 with A5); 221 and 227 are still fine."""
        for value, state in ((221, "run"), (222, "hold"), (227, "hold"), (228, "abort")):
            self.assertEqual(guard()[1].evaluate({**OK, "pods_nonterminal": value}).state, state, value)
        for value, state in ((231, "run"), (232, "hold"), (235, "hold"), (236, "abort")):
            self.assertEqual(guard(a5=True)[1].evaluate({**OK, "pods_nonterminal": value}).state, state, value)

    def test_a_critical_metric_that_stays_unmeasured_holds_after_the_grace_period(self):
        c, g = guard()
        sample = {k: v for k, v in OK.items() if k != "pg_backends"}
        self.assertEqual(g.evaluate(sample).state, "run")               # inside the grace period
        c.t = 29
        self.assertEqual(g.evaluate(sample).state, "run")
        c.t = 31
        d = g.evaluate(sample)
        self.assertEqual(d.state, "hold")
        self.assertIn("pg_backends", d.reasons[0])
        self.assertIn("fail closed", d.reasons[0])
        c.t = 40
        self.assertEqual(g.evaluate(OK).state, "hold")                  # measured again: the normal 2 min clear period applies
        c.t = 170
        self.assertEqual(g.evaluate(OK).state, "run")

    def test_a_metric_that_flickers_does_not_start_the_fail_closed_clock_early(self):
        c, g = guard()
        no_pg = {k: v for k, v in OK.items() if k != "pg_backends"}
        g.evaluate(no_pg)
        c.t = 20
        g.evaluate(OK)
        c.t = 40
        self.assertEqual(g.evaluate(no_pg).state, "run")                # the clock restarted at 40
        c.t = 69
        self.assertEqual(g.evaluate(no_pg).state, "run")
        c.t = 71
        self.assertEqual(g.evaluate(no_pg).state, "hold")

    def test_a_non_critical_metric_unmeasured_is_only_a_warning(self):
        c, g = guard()
        c.t = 500
        d = g.evaluate(OK)
        self.assertEqual(d.state, "run")
        self.assertIn("psi_cpu_some_avg10", d.unmeasured)

    def test_every_rule_the_table_calls_critical_is_flagged(self):
        crit = {r.name for r in DEFAULT_RULES if r.critical}
        for name in ("pg_backends", "bench_nats", "udp_errors", "pods", "nodeprobe", "real_sources", "real_pod_incident"):
            self.assertIn(name, crit)

    def test_two_real_source_episodes_in_one_stage_abort(self):
        c, g = guard()
        bad = {**OK, "real_sources_bad": 1}
        self.assertEqual(g.evaluate(bad).state, "hold")                 # episode 1: a normal reconnect, a HOLD
        c.t = 10
        self.assertEqual(g.evaluate(OK).state, "hold")
        c.t = 20
        d = g.evaluate(bad)                                             # episode 2 inside the same stage: ABORT at once (not after 30 s)
        self.assertEqual(d.state, "abort")
        self.assertIn("two in one stage", d.reasons[0])

    def test_episode_budget_is_per_stage_and_a_long_episode_is_one_episode(self):
        c, g = guard()
        bad = {**OK, "real_sources_bad": 1}
        for t in (0, 5, 10, 15):
            c.t = t
            self.assertEqual(g.evaluate(bad).state, "hold")             # one long episode (still inside the 30 s sustain)
        c.t = 20
        g.evaluate(OK)
        g.stage_start()
        c.t = 30
        self.assertEqual(g.evaluate(bad).state, "hold")                 # first episode of the next stage

    def test_unmeasured_fail_closed_can_be_switched_off_for_one_rule_tests(self):
        c, g = guard(unmeasured_grace_s=None)
        c.t = 1000
        self.assertEqual(g.evaluate({"node_cpu_busy_pct": 10}).state, "run")


if __name__ == "__main__":
    unittest.main()
