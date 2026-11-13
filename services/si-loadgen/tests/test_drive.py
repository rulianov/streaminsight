import unittest

from si_loadgen import drive as D

GIB = 2**30
BUDGET = D.NodeBudget(allocatable_cpu_m=88000, allocatable_mem=62 * GIB, nonbench_cpu_m=20000, nonbench_mem=5 * GIB, quota_pods=110)


class Fake:
    """An environment on a fake clock: pods become ready `ready_after` s after set_population."""

    def __init__(self, ready_after=10.0, guard_script=None):
        self.t = 0.0
        self.pop = 0
        self.set_at = 0.0
        self.ready_after = ready_after
        self.events = []
        self.l1 = []
        self.guard_script = guard_script or (lambda t: {"state": "run"})
        self.populations = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def set_population(self, n):
        self.pop, self.set_at = n, self.t
        self.populations.append(n)

    def ready_count(self):
        return self.pop if self.t - self.set_at >= self.ready_after else 0

    def guard(self):
        return self.guard_script(self.t)

    def record(self, e):
        self.events.append(e)

    def teardown_l1(self, reason):
        self.l1.append(reason)


class Sizing(unittest.TestCase):
    def test_headroom_and_ceiling(self):
        self.assertEqual(D.headroom(100), 115)
        self.assertEqual(D.headroom(100, a5=True), 125)
        self.assertEqual(D.headroom(230), 0)

    def test_cycle13_request_model(self):
        cpu, mem = D.pod_requests(20)
        self.assertEqual(cpu, 255)
        self.assertEqual(mem, int(75 * 2**20 + 1.06 * (20e6 / 8 * 60) + 10 * 2**20))
        self.assertEqual(D.pod_requests(0, 0)[0], 75)

    def test_admission_follows_ceiling_quota_and_resource_budget(self):
        self.assertTrue(D.admit(50, 20, BUDGET, 100)[0])
        ok, why = D.admit(115, 20, BUDGET, 100)
        self.assertFalse(ok)
        self.assertIn("quota", why)
        small = D.NodeBudget(88000, 62 * GIB, 20000, 5 * GIB, 500)
        ok, why = D.admit(120, 20, small, 100)
        self.assertFalse(ok)
        self.assertIn("ceiling", why)
        ok, why = D.admit(60, 50, D.NodeBudget(88000, 62 * GIB, 20000, 55 * GIB, 500), 10)
        self.assertFalse(ok)
        self.assertIn("memory", why)                        # 60 pods x 490 MiB: the 50 Mb/s memory rule bites first
        self.assertTrue(D.admit(120, 20, small, 100, a5=True)[0])

    def test_quota_counts_the_infrastructure_pods_too(self):
        """D11: the ResourceQuota `pods` of si-c14-bench is H + 6 (05-setup.sh) because it counts the 6 infra pods; the driver must apply the same rule."""
        h = D.headroom(100)                                                   # 221 - 100 - 6 = 115
        budget = D.NodeBudget(88000, 62 * GIB, 20000, 5 * GIB, h + D.INFRA_PODS)
        self.assertTrue(D.admit(h, 5, budget, 100)[0])                        # H workload pods + 6 infra = the quota exactly
        small = D.NodeBudget(88000, 62 * GIB, 20000, 5 * GIB, h)              # a quota of only H (the old setup) would refuse the last 6 pods the driver wanted
        ok, why = D.admit(h, 5, small, 100)
        self.assertFalse(ok)
        self.assertIn("quota", why)

    def test_step_lists_and_holds(self):
        self.assertEqual(D.steps_for("D20", 119), [10, 50, 100, 119])
        self.assertEqual(D.steps_for("D20", 60), [10, 50, 60])
        self.assertEqual(D.steps_for("P", 119), [0, 25, 50, 100, 119])
        self.assertEqual(D.steps_for("D50", 119), [10, 25, 50, 119])
        self.assertEqual(D.hold_seconds("D20", 10, False), 1800)
        self.assertEqual(D.hold_seconds("D20", 119, True), 7200)
        self.assertEqual(D.hold_seconds("D50", 60, True), 3600)
        self.assertEqual(D.hold_seconds("P", 10, False), 600)


class Objects(unittest.TestCase):
    def test_livesource_is_labelled_and_complete(self):
        cr = D.livesource("c14-d20-0001", "c14-d20-0001", D.loopback_url(20), "si-c14-bench")
        self.assertEqual(cr["metadata"]["labels"]["streaminsight.io/bench"], "c14")
        for key in ("sourceId", "url", "interface", "enabled", "expectedBitrateBps", "captureSeconds", "position", "limits", "link"):
            self.assertIn(key, cr["spec"])
        self.assertEqual(cr["spec"]["interface"], "")
        self.assertTrue(cr["spec"]["url"].startswith("file:///opt/si-loadgen/ts/20.ts?realtime=1"))

    def test_sleep_pod_never_preempts_and_is_tiny(self):
        pod = D.sleep_pod("c14-sleep-0", "si-c14-bench", "img")
        self.assertEqual(pod["spec"]["priorityClassName"], "si-bench")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["requests"], {"cpu": "1m", "memory": "8Mi"})
        self.assertEqual(pod["metadata"]["labels"]["streaminsight.io/bench"], "c14")

    def test_token_bucket_paces_creates(self):
        t = [0.0]
        slept = []

        def sleep(s):
            slept.append(s)
            t[0] += s
        b = D.TokenBucket(10, 20, clock=lambda: t[0], sleep=sleep)
        for _ in range(60):
            b.take()
        self.assertAlmostEqual(t[0], 4.0, delta=0.2)         # 60 creates, 20 burst + 40 at 10/s


class Stage(unittest.TestCase):
    def run_stage(self, env, steps=(10, 20), **kw):
        return D.run_stage("D20", list(steps), 20, env, BUDGET, 100, tick_s=5, settle_s=10, ready_timeout_s=60,
                           holds_by_hold_secs=lambda s, n, last: 20, **kw)

    def test_happy_path_runs_every_step_and_empties_at_the_end(self):
        env = Fake()
        r = self.run_stage(env)
        self.assertEqual((r.status, r.steps_done, r.top_admitted), ("pass", [10, 20], 20))
        self.assertEqual(env.populations, [10, 20, 0])
        self.assertEqual(env.l1, [])
        self.assertEqual([e["event"] for e in env.events if e["event"].startswith("step")], ["step.start", "step.ready", "step.done", "step.start", "step.ready", "step.done"])

    def test_inadmissible_step_is_skipped_and_the_last_admitted_is_the_top(self):
        env = Fake()
        r = D.run_stage("D20", [10, 119], 20, env, BUDGET, 100, tick_s=5, settle_s=10, ready_timeout_s=60, holds_by_hold_secs=lambda *a: 10)
        self.assertEqual((r.steps_done, r.top_admitted), ([10], 10))
        self.assertEqual(r.skipped[0][0], 119)

    def test_c1_admits_by_enabled_crs_not_by_the_cr_count(self):
        env = Fake()
        r = self.run_stage(env, steps=(500,), real_cap=50)                     # 500 CRs, 50 enabled: only 50 pods count against the ceiling
        self.assertEqual((r.status, r.steps_done, r.skipped), ("pass", [500], []))
        self.assertTrue(self.run_stage(Fake(), steps=(500,)).skipped)           # without the cap the CR count is taken as pods and refused

    def test_abort_runs_l1_immediately_and_fails_the_stage(self):
        env = Fake(guard_script=lambda t: {"state": "abort", "reasons": ["mem_available_gib=7"]} if t > 30 else {"state": "run"})
        r = self.run_stage(env)
        self.assertEqual(r.status, "aborted")
        self.assertIn("mem_available_gib=7", r.reasons[0])
        self.assertEqual(len(env.l1), 1)
        self.assertLess(env.t, 50)

    def test_hold_pauses_the_step_clock_and_resumes(self):
        env = Fake(guard_script=lambda t: {"state": "hold", "reasons": ["pods"], "holds": 1} if 20 <= t < 60 else {"state": "run"})
        r = self.run_stage(env, steps=(10,))
        self.assertEqual(r.status, "pass")
        self.assertGreaterEqual(env.t, 10 + 20 + 40)          # ready after 10, settle 10 + hold 20 of RUN time, plus the 40 s of HOLD
        self.assertEqual(r.holds, 1)
        self.assertTrue(any(e["event"] == "stage.hold" for e in env.events))

    def test_pods_that_never_become_ready_abort_the_stage(self):
        env = Fake(ready_after=10_000)
        r = self.run_stage(env)
        self.assertEqual(r.status, "aborted")
        self.assertIn("ready", r.reasons[0])
        self.assertEqual(len(env.l1), 1)

    def test_a_stuck_hold_hits_the_stage_deadline(self):
        env = Fake(guard_script=lambda t: {"state": "hold", "reasons": ["x"], "holds": 1} if t > 15 else {"state": "run"})
        r = self.run_stage(env, steps=(10,))
        self.assertEqual(r.status, "deadline")
        self.assertEqual(len(env.l1), 1)


if __name__ == "__main__":
    unittest.main()


class Fake2(unittest.TestCase):
    def test_fake_node_stages_are_bounded_by_the_cp_quota_not_the_node(self):
        self.assertTrue(D.admit(2000, 5, BUDGET, 200, fake=True)[0])
        self.assertFalse(D.admit(5101, 5, BUDGET, 0, fake=True)[0])
        self.assertFalse(D.admit(2000, 5, BUDGET, 200)[0])                  # the same population on the real node is refused
        self.assertEqual(D.steps_for("C2", 119), [2000])
        self.assertEqual(D.steps_for("C2P", 119), [50])
        self.assertEqual(D.hold_seconds("C2", 2000, True), 1800)

    def test_c1_enabled_cap_counts_disabled_crs_as_ready(self):
        class Api:
            def __init__(self):
                self.created = []

            def list(self, kind, ns, sel=""):
                return []

            def create(self, kind, ns, body):
                self.created.append(body)

        kube = Api()
        env = D.ClusterEnv(kube, "si-c14-bench", "d", 5, enabled_max=3)
        env.bucket = D.TokenBucket(1000, 1000)
        env.set_population(5)
        flags = [c["spec"]["enabled"] for c in kube.created]
        self.assertEqual(flags, [True, True, True, False, False])
