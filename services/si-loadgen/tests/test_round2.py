"""Round 2: stage C3/R (ProbeRollout + rollout action), stage C4 (bare kwok pods, health-service scaling), telemetry gaps, softirq cores, stage M run plan."""
import unittest

from si_loadgen import collect as C, drive as D, nodeprobe as N
from si_loadgen.kubeapi import KubeError

from .test_drive import BUDGET, Fake


class RolloutEnv(Fake):
    """The operator's ProbeRollout.status as a function of time: after set_rollout_image it Progresses for `take` s, then is Complete. Status is refreshed every 15 s (stale between)."""

    def __init__(self, take=100.0, total=1000, stale_complete=True, never=False, **kw):
        super().__init__(**kw)
        self.take, self.total, self.never, self.stale_complete = take, total, never, stale_complete
        self.image, self.changed_at, self.images, self.ensured = None, None, [], []

    def ensure_rollout(self, image):
        self.ensured.append(image)
        self.image = image

    def set_rollout_image(self, image):
        self.images.append(image)
        self.image, self.changed_at = image, self.t

    def rollout_status(self):
        if self.changed_at is None:
            return {"phase": "Complete", "updated": self.total, "total": self.total, "failed": 0}
        dt = self.t - self.changed_at
        if self.never:
            return {"phase": "Progressing", "updated": 1, "total": self.total, "failed": 0}
        if dt < 15 and self.stale_complete:
            return {"phase": "Complete", "updated": self.total, "total": self.total, "failed": 0}      # the operator has not written the new status yet
        if dt < self.take:
            return {"phase": "Progressing", "updated": int(self.total * dt / self.take), "total": self.total, "failed": 0}
        return {"phase": "Complete", "updated": self.total, "total": self.total, "failed": 0}


def stage_with(env, action, steps=(1000,), stage="C3"):
    return D.run_stage(stage, list(steps), 5, env, BUDGET, 200, tick_s=5, settle_s=10, ready_timeout_s=60, fake=True, hold_action=action)


class RolloutAction(unittest.TestCase):
    def action(self, env, stage="C3", **kw):
        return lambda n, watch, reasons: D.rollout_action(env, stage, "img:1", "img:1-c3", watch, reasons, **kw)

    def test_rollout_then_rollback_with_timings_and_events(self):
        env = RolloutEnv(take=100)
        r = stage_with(env, self.action(env))
        self.assertEqual(r.status, "pass")
        self.assertEqual(env.ensured, ["img:1"])
        self.assertEqual(env.images, ["img:1-c3", "img:1"])
        ev = [e for e in env.events if e["event"].startswith(("rollout", "rollback"))]
        names = [e["event"] for e in ev]
        for n in ("rollout.start", "rollout.done", "rollback.start", "rollback.done"):
            self.assertIn(n, names)
        done = next(e for e in ev if e["event"] == "rollout.done")
        self.assertTrue(100 <= done["seconds"] <= 130, done)
        self.assertEqual((done["updated"], done["total"]), (1000, 1000))
        self.assertLess(names.index("rollout.done"), names.index("rollback.start"))

    def test_a_stale_complete_right_after_the_patch_is_not_taken_for_done(self):
        env = RolloutEnv(take=60)
        r = stage_with(env, self.action(env, quiet_s=45))
        self.assertEqual(r.status, "pass")
        done = next(e for e in env.events if e["event"] == "rollout.done")
        self.assertGreaterEqual(done["seconds"], 60)

    def test_a_tiny_rollout_that_finishes_between_status_writes_completes_after_the_quiet_time(self):
        env = RolloutEnv(take=0, total=3, stale_complete=False)
        r = stage_with(env, self.action(env, quiet_s=30))
        self.assertEqual(r.status, "pass")
        done = next(e for e in env.events if e["event"] == "rollout.done")
        self.assertGreaterEqual(done["seconds"], 30)

    def test_a_rollout_that_never_completes_aborts_the_stage_with_l1(self):
        env = RolloutEnv(never=True)
        r = stage_with(env, self.action(env, timeout_s=120))
        self.assertEqual(r.status, "aborted")
        self.assertIn("rollout not complete", r.reasons[0])
        self.assertEqual(len(env.l1), 1)
        self.assertTrue(any(e["event"] == "rollout.timeout" for e in env.events))

    def test_a_guard_hold_pauses_the_rollout_clock_and_an_abort_ends_it(self):
        env = RolloutEnv(take=100, guard_script=lambda t: {"state": "hold", "reasons": ["x"], "holds": 1} if 60 <= t < 200 else {"state": "run"})
        r = stage_with(env, self.action(env, timeout_s=300))
        self.assertEqual(r.status, "pass")                        # 140 s of HOLD did not count against the 300 s run-time budget
        env = RolloutEnv(take=100, guard_script=lambda t: {"state": "abort", "reasons": ["real_sources"]} if t > 80 else {"state": "run"})
        r = stage_with(env, self.action(env))
        self.assertEqual(r.status, "aborted")
        self.assertEqual(len(env.l1), 1)

    def test_planned_time_covers_both_directions_at_the_gate_limit(self):
        self.assertEqual(D.steps_for("C3", 119), [1000])
        self.assertEqual(D.steps_for("R", 119), [100])
        self.assertEqual(D.steps_for("R", 60), [60])
        self.assertGreaterEqual(D.hold_seconds("C3", 1000, True), 2 * 1800)
        self.assertEqual(D.hold_seconds("R", 100, True), D.hold_seconds("C3", 1000, True))


class RestartTracking(unittest.TestCase):
    def test_restarts_of_pods_replaced_during_the_rollout_still_count_and_are_recorded(self):
        class E(RolloutEnv):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.seen = {}

            def restart_total(self):
                n = 1 if 30 <= self.t < 90 else 0              # one pod restarts for a while, then is replaced (gone from the list)
                self.seen["probe-a"] = max(self.seen.get("probe-a", 0), n)
                return sum(self.seen.values())
        env = E(take=100)
        r = stage_with(env, lambda n, watch, reasons: D.rollout_action(env, "R", "img:1", "img:2", watch, reasons, track_restarts=True), stage="R")
        self.assertEqual(r.status, "pass")
        ev = [e for e in env.events if e["event"] == "restarts"]
        self.assertEqual([e["total"] for e in ev], [1])

    def test_cluster_env_keeps_the_per_pod_maximum(self):
        kube = FakeKube()
        env = D.ClusterEnv(kube, "si-c14-bench", "d", 20)
        pod = lambda name, n: {"metadata": {"name": name, "labels": {"streaminsight.io/bench": "c14"}}, "status": {"containerStatuses": [{"restartCount": n}]}}
        kube.objs[("pods", "si-c14-bench", "probe-a")] = pod("probe-a", 2)
        kube.objs[("pods", "si-c14-bench", "probe-b")] = pod("probe-b", 0)
        self.assertEqual(env.restart_total(), 2)
        del kube.objs[("pods", "si-c14-bench", "probe-a")]                           # replaced: its restarts stay counted
        kube.objs[("pods", "si-c14-bench", "probe-c")] = pod("probe-c", 1)
        self.assertEqual(env.restart_total(), 3)


class Objects(unittest.TestCase):
    def test_proberollout_is_labelled_for_the_bench_and_matches_the_crd(self):
        pr = D.proberollout("si-c14-cp", "img:1")
        self.assertEqual((pr["kind"], pr["metadata"]["name"]), ("ProbeRollout", "default"))
        self.assertEqual(pr["metadata"]["labels"]["streaminsight.io/bench"], "c14")
        self.assertEqual(pr["spec"], {"image": "img:1", "maxUnavailablePercent": 5.0, "strategy": "auto", "paused": False})

    def test_bare_pod_only_fits_kwok_fake_nodes_and_is_tiny(self):
        pod = D.bare_pod("c14-bare-00001", "si-c14-cp")
        self.assertEqual(pod["metadata"]["labels"]["streaminsight.io/bench"], "c14")
        self.assertEqual(pod["spec"]["tolerations"][0]["key"], "kwok.x-k8s.io/node")
        terms = pod["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual(terms[0]["matchExpressions"][0], {"key": "type", "operator": "In", "values": ["kwok"]})
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["requests"], {"cpu": "1m", "memory": "1Mi"})
        self.assertEqual(pod["spec"]["priorityClassName"], "si-bench")

    def test_c4_steps_and_admission(self):
        self.assertEqual(D.steps_for("C4", 119), [2000, 5000])
        self.assertTrue(D.admit(5000, 5, BUDGET, 200, fake=True)[0])
        self.assertEqual(D.hold_seconds("C4", 2000, False), 1200)


class FakeKube:
    """Just enough BenchGuardKube for ClusterEnv: lists/creates/deletes/patches in memory."""

    def __init__(self):
        self.objs = {}
        self.calls = []
        self.api = self

    def ns_path(self, kind, ns, name=None):
        return f"{kind}/{ns}/{name or ''}"

    def get(self, path):
        kind, ns, name = path.split("/")
        if (kind, ns, name) not in self.objs:
            raise KubeError(404, "nf")
        return self.objs[(kind, ns, name)]

    def list(self, kind, ns, selector=""):
        want = dict(p.split("=") for p in selector.split(",") if p)
        return [o for (k, n, _), o in self.objs.items() if k == kind and n == ns and all((o["metadata"].get("labels") or {}).get(a) == b for a, b in want.items())]

    def create(self, kind, ns, body):
        self.calls.append(("create", kind, body["metadata"]["name"]))
        self.objs[(kind, ns, body["metadata"]["name"])] = body

    def delete(self, kind, ns, name, grace_s=5):
        self.calls.append(("delete", kind, name))
        self.objs.pop((kind, ns, name), None)

    def patch(self, kind, ns, name, patch):
        self.calls.append(("patch", kind, name, patch))
        obj = self.objs[(kind, ns, name)]
        for k, v in patch.items():
            obj.setdefault(k, {}).update(v) if isinstance(v, dict) else obj.__setitem__(k, v)


class ClusterEnvRound2(unittest.TestCase):
    def env(self, **kw):
        kube = FakeKube()
        env = D.ClusterEnv(kube, "si-c14-cp", "d", 5, **kw)
        env.bucket = D.TokenBucket(10**6, 10**6)
        env.bare_bucket = D.TokenBucket(10**6, 10**6)
        return kube, env

    def test_c4_pods_beyond_the_cr_cap_are_bare_and_shrink_back(self):
        kube, env = self.env(cr_cap=2000)
        env.set_population(2100)
        kinds = [c[1] for c in kube.calls if c[0] == "create"]
        self.assertEqual((kinds.count("livesources"), kinds.count("pods")), (2000, 100))
        env.set_population(2000)
        self.assertEqual(len(kube.list("pods", "si-c14-cp", "app=c14-bare")), 0)
        self.assertEqual(len(kube.list("livesources", "si-c14-cp")), 2000)

    def test_ensure_rollout_creates_then_patches_and_status_is_read(self):
        kube, env = self.env()
        env.ensure_rollout("img:1")
        self.assertEqual(kube.objs[("proberollouts", "si-c14-cp", "default")]["spec"]["image"], "img:1")
        env.ensure_rollout("img:2")
        env.set_rollout_image("img:3")
        self.assertEqual(kube.objs[("proberollouts", "si-c14-cp", "default")]["spec"]["image"], "img:3")
        self.assertIsNone(env.rollout_status())
        kube.objs[("proberollouts", "si-c14-cp", "default")]["status"] = {"phase": "Complete", "updated": 1, "total": 1}
        self.assertEqual(env.rollout_status()["phase"], "Complete")

    def test_scale_hs_patches_the_scratch_deployment_in_the_bench_namespace(self):
        kube, env = self.env()
        kube.objs[("deployments", "si-c14-bench", "c14-hs")] = {"metadata": {"name": "c14-hs", "labels": {"streaminsight.io/bench": "c14"}}, "spec": {"replicas": 0}}
        env.scale_hs(3)
        self.assertEqual(kube.objs[("deployments", "si-c14-bench", "c14-hs")]["spec"]["replicas"], 3)


class HsAction(unittest.TestCase):
    def test_scale_up_hold_scale_down_with_events(self):
        class E(Fake):
            replicas = []

            def scale_hs(self, n):
                self.replicas.append((self.t, n))
        env = E()
        r = D.run_stage("C4", [2000], 5, env, BUDGET, 200, tick_s=5, settle_s=10, ready_timeout_s=60, fake=True,
                        hold_action=lambda n, watch, reasons: D.hs_action(env, "C4", 100, watch, reasons))
        self.assertEqual(r.status, "pass")
        self.assertEqual([n for _, n in env.replicas], [3, 0])
        self.assertGreaterEqual(env.replicas[1][0] - env.replicas[0][0], 100)
        scale = [e for e in env.events if e["event"] == "hs.scale"]
        self.assertEqual([e["replicas"] for e in scale], [3, 0])


class Gaps(unittest.TestCase):
    def test_closed_gaps_are_the_max_and_silent_sources_are_counted_apart(self):
        t = [0.0]
        g = C.GapTracker(clock=lambda: t[0])
        for s in ("a", "b"):
            g.observe(s)
        for _ in range(10):
            t[0] += 1
            g.observe("a")
            if t[0] not in (5, 6, 7, 8, 9):                           # b is silent from t=4 to t=10: a 6 s gap closed at t=10
                g.observe("b")
        snap = g.snapshot()
        self.assertEqual(snap["max_gap_s"], 6.0)
        self.assertEqual(snap["worst"][0][0], "b")
        self.assertEqual(snap["gaps_over_5s"], 1)
        self.assertEqual(g.snapshot()["max_gap_s"], 0.0)               # reset after a snapshot
        t[0] += 30
        g.observe("a")
        self.assertEqual(g.snapshot()["silent_now"], 1)                # b never came back: visible, not a gap

    def test_a_replaced_pod_that_publishes_at_once_is_a_short_gap(self):
        g = C.GapTracker(clock=lambda: 0.0)
        for ts in (0.0, 1.0, 2.0, 2.4, 3.4):
            g.observe("s", at=ts)
        self.assertAlmostEqual(g.snapshot()["max_gap_s"], 1.0)


class SoftirqCores(unittest.TestCase):
    def test_whole_node_softirq_in_cores(self):
        prev = {"user": 0, "nice": 0, "system": 0, "idle": 0, "iowait": 0, "irq": 0, "softirq": 0, "steal": 0}
        cur = {"user": 100, "nice": 0, "system": 100, "idle": 700, "iowait": 0, "irq": 0, "softirq": 100, "steal": 0}
        self.assertAlmostEqual(N.softirq_cores(prev, cur, 8), 0.8)
        self.assertEqual(N.softirq_cores(prev, prev, 8), 0.0)


if __name__ == "__main__":
    unittest.main()
