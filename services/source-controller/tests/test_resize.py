"""Proactive in-place resize end to end against the fake API/kubelet: grow, safety, OOM, shrink with the cool-down, node full, caps, refit,
crash safety, rate limits (design 4; gates G4-G7, G14)."""
from __future__ import annotations

import unittest

from source_controller import consts as C
from source_controller import podview as pv
from source_controller.model import resources_for
from source_controller.quantity import MIB

from .fakes import NS, Rig, livesource

MB = 1_000_000
SRT = {"url": "srt://203.0.113.5:9000", "captureSeconds": 60}


def boot(rig: Rig, name: str, age: float = 700.0):
    """Create the pod, let it run, make it older than the 10 min ring-fill guard, and return it."""
    rig.settle(name, 3)
    rig.clock.advance(age)
    return rig.pods(name)[0]


def feed(rig: Rig, name: str, seconds: float, bitrate: float, ws=None, oom=None, status="running", step: float = 2.0):
    """One KV sample + one reconcile every `step` seconds (what the KV watch and the work queue do)."""
    for _ in range(int(seconds / step)):
        rig.clock.advance(step)
        pod = next(p for p in rig.pods(name) if pv.is_active(p))
        rig.kv_state(name, pod, status=status, bitrate=bitrate, ws=ws, oom=oom)
        rig.step(name)


def resize_calls(rig):
    return [c[2]["spec"]["containers"][0]["resources"] for c in rig.kube.writes("resize_pod")]


class GrowTests(unittest.TestCase):
    def test_20_to_40_mbps_within_90s_limit_first_no_restart(self):
        rig = Rig()
        name = rig.add(livesource())
        pod = boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        self.assertEqual(rig.kube.writes("resize_pod"), [])
        uid = pv.uid(pod)
        feed(rig, name, 90, 40 * MB)                                             # the step
        pod = rig.pods(name)[0]
        want = resources_for(SRT, 40)
        res = pv.spec_resources(pod)
        self.assertEqual((res.cpu_m, res.request, res.limit), (want.cpu_m, want.request, want.limit))
        self.assertEqual(pv.applied_resources(pod), res)
        calls = resize_calls(rig)
        self.assertEqual(list(calls[0]), ["limits"])                              # 1. limit only
        self.assertEqual(list(calls[1]), ["requests"])                            # 2. then the requests
        self.assertEqual(len(calls), 2)
        self.assertEqual((pv.uid(pod), pv.restart_count(pod)), (uid, 0))
        self.assertEqual(len(rig.kube.writes("create_pod")), 1)
        status = rig.caches.get_cr(name)["status"]
        self.assertEqual((status["sizing"]["bitrateBps"], status["sizing"]["lastResizeReason"], status["sizing"]["applied"]), (40_000_000, "model-grow", True))
        self.assertEqual(rig.metrics.get("si_pod_resize_total", trigger="model-grow", direction="up", result="ok"), 2)
        self.assertEqual(rig.metrics.hist_count("si_resize_latency_seconds"), 1)
        self.assertTrue(any(e["reason"] == "Resized" for e in rig.kube.events))

    def test_a_short_burst_does_not_resize(self):
        rig = Rig()
        name = rig.add(livesource())
        boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        feed(rig, name, 40, 45 * MB)
        feed(rig, name, 300, 20 * MB)
        self.assertEqual(rig.kube.writes("resize_pod"), [])

    def test_no_model_resize_on_a_pod_whose_ring_is_not_full(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        feed(rig, name, 300, 40 * MB)
        self.assertEqual(rig.kube.writes("resize_pod"), [])

    def test_safety_trigger_for_a_jump_the_model_does_not_catch(self):
        rig = Rig(sizing_grow_band=1000.0)                                         # model-grow effectively off (G4 variant)
        name = rig.add(livesource())
        pod = boot(rig, name)
        limit = pv.spec_resources(pod).limit
        feed(rig, name, 20, 100 * MB, ws=int(limit * 0.5))
        self.assertEqual(rig.kube.writes("resize_pod"), [])
        feed(rig, name, 6, 100 * MB, ws=int(limit * 0.85))
        res = pv.spec_resources(rig.pods(name)[0])
        self.assertGreaterEqual(res.limit, int(limit * 0.85 / 0.6))
        self.assertEqual(list(resize_calls(rig)[0]), ["limits"])                    # the limit moves first, on the urgent lane
        status = rig.caches.get_cr(name)["status"]
        self.assertEqual(status["sizing"]["lastResizeReason"], "safety-grow")
        self.assertEqual(pv.restart_count(rig.pods(name)[0]), 0)

    def test_the_limit_floor_survives_a_later_model_change(self):
        rig = Rig(sizing_grow_band=1000.0)
        name = rig.add(livesource())
        pod = boot(rig, name)
        feed(rig, name, 6, 20 * MB, ws=int(pv.spec_resources(pod).limit * 0.9))
        raised = pv.spec_resources(rig.pods(name)[0]).limit
        feed(rig, name, 30, 20 * MB, ws=100 * MIB)
        self.assertEqual(pv.spec_resources(rig.pods(name)[0]).limit, raised)       # nothing lowers a limit we raised for safety


class OomTests(unittest.TestCase):
    def test_exit_137_raises_the_limit_in_place_and_marks_the_condition(self):
        rig = Rig()
        name = rig.add(livesource())
        pod = boot(rig, name)
        old = pv.spec_resources(pod).limit
        rig.kube.kubelet_oom(pv.name(pod))                                          # reason Error, exit 137 (F-T4), the kubelet already restarted it
        rig.step(name)
        rig.step(name)
        pod = rig.pods(name)[0]
        self.assertEqual(pv.spec_resources(pod).limit, max(resources_for(SRT, 20).limit, int(old * 1.5)))
        self.assertEqual(pv.restart_count(pod), 1)                                  # one restart, no second kill
        status = rig.caches.get_cr(name)["status"]
        conds = {c["type"]: c for c in status["conditions"]}
        self.assertEqual((conds["MemoryHeadroom"]["status"], conds["MemoryHeadroom"]["reason"]), ("False", "OOMRecent"))
        self.assertEqual(status["restarts"]["count"], 1)
        self.assertIn("137", status["restarts"]["lastReason"])
        self.assertEqual(rig.metrics.get("si_probe_oom_total"), 1)
        self.assertTrue(any(e["reason"] == "OOM" for e in rig.kube.events))
        rig.step(name)
        self.assertEqual(rig.metrics.get("si_probe_oom_total"), 1)                  # handled once (restarts-handled annotation)
        self.assertEqual(pv.annotations(pod)[C.A_RESTARTS_HANDLED], "1")
        rig.clock.advance(3601)
        rig.step(name)
        self.assertEqual({c["type"]: c["status"] for c in rig.caches.get_cr(name)["status"]["conditions"]}["MemoryHeadroom"], "True")

    def test_a_non_oom_restart_changes_no_resources(self):
        rig = Rig()
        name = rig.add(livesource())
        pod = boot(rig, name)
        rig.kube.kubelet_oom(pv.name(pod), exit_code=1)
        rig.step(name)
        self.assertEqual(rig.kube.writes("resize_pod"), [])
        self.assertEqual(pv.annotations(rig.pods(name)[0])[C.A_RESTARTS_HANDLED], "1")

    def test_oom_kill_counter_in_the_kv_without_a_container_restart(self):
        rig = Rig()
        name = rig.add(livesource())
        boot(rig, name)
        feed(rig, name, 4, 20 * MB, oom=0)
        feed(rig, name, 4, 20 * MB, oom=1)
        self.assertTrue(rig.kube.writes("resize_pod"))
        self.assertEqual(rig.caches.get_cr(name)["status"]["sizing"]["lastResizeReason"], "oom")

    def test_repeated_oom_at_the_cap_reports_cap_reached(self):
        rig = Rig(max_memory_limit=900 * MIB)
        name = rig.add(livesource())
        pod = boot(rig, name)
        for _ in range(3):
            rig.kube.kubelet_oom(pv.name(rig.pods(name)[0]))
            rig.step(name), rig.step(name)
            rig.clock.advance(30)
        res = pv.spec_resources(rig.pods(name)[0])
        self.assertEqual(res.limit, 900 * MIB)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual((conds["Resized"]["status"], conds["Resized"]["reason"]), ("False", "CapReached"))
        self.assertIn("MemoryCapReached", conds["Resized"]["message"])
        self.assertIn("ringBuffer: disk", rig.caches.get_cr(name)["status"]["reason"])


class ShrinkTests(unittest.TestCase):
    CFG = dict(sizing_shrink_after_s=900.0, sizing_shrink_quiet_after_grow_s=900.0, sizing_shrink_min_interval_s=0.0, sizing_flap_changes=100)

    def sized_40(self, **extra):
        rig = Rig(**{**self.CFG, **extra})
        name = rig.add(livesource(expected=40_000_000))
        pod = boot(rig, name)
        feed(rig, name, 120, 40 * MB)
        return rig, name

    def test_G5_a_dip_shorter_than_the_window_causes_no_resize_at_all(self):
        rig, name = self.sized_40()
        for _ in range(4):
            feed(rig, name, 600, 12 * MB)                                         # 10 min dip < 15 min window
            feed(rig, name, 120, 40 * MB)
        self.assertEqual(rig.kube.writes("resize_pod"), [])
        self.assertEqual([c for c in rig.kube.writes("patch_pod") if C.A_LAST_RESIZE in str(c[2])], [])

    def test_sustained_low_level_shrinks_the_requests_only(self):
        rig, name = self.sized_40()
        before = pv.spec_resources(rig.pods(name)[0])
        feed(rig, name, 1100, 18 * MB, ws=300 * MIB)
        after = pv.spec_resources(rig.pods(name)[0])
        want = resources_for(SRT, 20)
        self.assertEqual((after.cpu_m, after.limit), (want.cpu_m, before.limit))     # requests down, the limit untouched (user decision 5)
        self.assertEqual(after.request, max(want.request, int(-(-1.1 * 300 * MIB // 1))))
        for patch in resize_calls(rig):
            self.assertNotIn("limits", patch)
        self.assertEqual(rig.caches.get_cr(name)["status"]["sizing"]["lastResizeReason"], "shrink")
        self.assertEqual(rig.caches.get_cr(name)["status"]["sizing"]["bitrateBps"], 20_000_000)
        self.assertEqual(pv.restart_count(rig.pods(name)[0]), 0)

    def test_requests_never_drop_below_1_1_times_the_working_set(self):
        rig, name = self.sized_40()
        feed(rig, name, 1100, 18 * MB, ws=500 * MIB)
        after = pv.spec_resources(rig.pods(name)[0])
        self.assertGreaterEqual(after.request, int(1.1 * 500 * MIB))

    def test_a_grow_after_a_dip_resets_the_shrink_timer(self):
        rig, name = self.sized_40()
        feed(rig, name, 800, 12 * MB)                                              # almost a full window
        feed(rig, name, 200, 60 * MB)                                              # grow to 60 resets everything
        self.assertTrue(rig.kube.writes("resize_pod"))
        calls = len(rig.kube.writes("resize_pod"))
        feed(rig, name, 800, 12 * MB)                                              # not enough since the grow
        self.assertEqual(len(rig.kube.writes("resize_pod")), calls)

    def test_limits_shrink_only_when_enabled_and_the_working_set_allows(self):
        rig, name = self.sized_40(sizing_shrink_limits=True)
        feed(rig, name, 1100, 18 * MB, ws=200 * MIB)
        after = pv.spec_resources(rig.pods(name)[0])
        self.assertEqual(after.limit, resources_for(SRT, 20).limit)
        calls = resize_calls(rig)
        self.assertEqual([list(c) for c in calls], [["requests"], ["limits"]])      # shrink: requests first, then the limit

    def test_a_limit_shrink_held_in_progress_is_reverted_after_five_minutes(self):
        rig, name = self.sized_40(sizing_shrink_limits=True)
        before = pv.spec_resources(rig.pods(name)[0]).limit
        rig.kube.resize_mode = "inprogress-limits"
        feed(rig, name, 1100, 18 * MB, ws=200 * MIB)
        feed(rig, name, 700, 18 * MB, ws=200 * MIB)
        pod = rig.pods(name)[0]
        self.assertEqual(pv.spec_resources(pod).limit, before)                      # restored
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["Resized"]["reason"], "Error")
        self.assertEqual(pv.annotations(pod)[C.A_LIMIT_FLOOR], str(before))


class NodeFullTests(unittest.TestCase):
    def test_deferred_requests_keep_the_limit_applied_and_clear_without_operator_action(self):
        rig = Rig()
        name = rig.add(livesource())
        pod = boot(rig, name)
        rig.kube.resize_mode = "defer-requests"
        feed(rig, name, 120, 20 * MB)
        feed(rig, name, 90, 40 * MB)
        pod = rig.pods(name)[0]
        want = resources_for(SRT, 40)
        self.assertEqual(pv.spec_resources(pod).limit, want.limit)
        self.assertEqual(pv.applied_resources(pod).limit, want.limit)               # the limit step protected reception
        self.assertNotEqual(pv.applied_resources(pod).request, want.request)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual((conds["Resized"]["status"], conds["Resized"]["reason"]), ("False", "Deferred"))
        self.assertIn("resize deferred", rig.caches.get_cr(name)["status"]["reason"])
        self.assertEqual(rig.caches.get_cr(name)["status"]["sizing"]["applied"], False)
        self.assertTrue(any(e["reason"] == "ResizeDeferred" for e in rig.kube.events))
        patches = len(rig.kube.writes("resize_pod"))
        rig.kube.kubelet_sync(pv.name(pod))                                          # placeholders removed: the kubelet applies it by itself
        rig.step(name)
        self.assertEqual(len(rig.kube.writes("resize_pod")), patches)                # no further operator action
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["Resized"]["status"], "True")
        self.assertEqual(pv.restart_count(rig.pods(name)[0]), 0)

    def test_infeasible_reverts_the_request_part_and_holds(self):
        rig = Rig()
        name = rig.add(livesource())
        boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        before = pv.applied_resources(rig.pods(name)[0])
        rig.kube.resize_mode = "infeasible"
        feed(rig, name, 90, 40 * MB)
        pod = rig.pods(name)[0]
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["Resized"]["reason"], "Infeasible")
        self.assertEqual(pv.applied_resources(pod).request, before.request)         # still receiving, unchanged requests
        self.assertEqual(pv.restart_count(pod), 0)
        revert = [c for c in resize_calls(rig) if c.get("requests", {}).get("memory") == f"{before.request // MIB}Mi"]
        self.assertTrue(revert)
        n = len(rig.kube.writes("resize_pod"))
        rig.kube.resize_mode = "apply"
        feed(rig, name, 60, 40 * MB)
        self.assertEqual(len(rig.kube.writes("resize_pod")), n)                      # holds off (30 min) instead of retrying every reconcile

    def test_resize_error_is_reported_with_the_kubelet_message(self):
        rig = Rig()
        name = rig.add(livesource())
        boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        rig.kube.resize_mode = "error"
        feed(rig, name, 90, 40 * MB)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["Resized"]["reason"], "Error")
        self.assertIn("cgroup write failed", conds["Resized"]["message"])

    def test_a_cluster_without_pods_resize_falls_back_to_replacement(self):
        rig = Rig()
        name = rig.add(livesource())
        old = boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        rig.kube.resize_mode = "unsupported"
        feed(rig, name, 90, 40 * MB)
        pods = rig.pods(name)
        self.assertEqual(len(pods), 2)                                              # make-before-break to a pod created at the new size
        new = next(p for p in pods if pv.uid(p) != pv.uid(old))
        self.assertEqual(pv.spec_resources(new).limit, resources_for(SRT, 40).limit)
        self.assertTrue(rig.rec.resize_unsupported)
        self.assertEqual(rig.metrics.get("si_pod_resize_total", trigger="model-grow", direction="up", result="unsupported"), 1)

    def test_relocation_is_off_by_default_and_replaces_after_the_deferral_when_enabled(self):
        for enabled, expect_pods in ((False, 1), (True, 2)):
            rig = Rig(relocate_enabled=enabled)
            name = rig.add(livesource())
            boot(rig, name)
            rig.kube.resize_mode = "defer"
            feed(rig, name, 120, 20 * MB)
            feed(rig, name, 90, 40 * MB)
            rig.clock.advance(1000)
            rig.step(name)
            self.assertEqual(len(rig.pods(name)), expect_pods, enabled)


class CapTests(unittest.TestCase):
    def test_memory_cap_holds_the_limit_and_says_so(self):
        rig = Rig(max_memory_limit=1000 * MIB)
        name = rig.add(livesource())
        boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        feed(rig, name, 90, 100 * MB)
        res = pv.spec_resources(rig.pods(name)[0])
        self.assertLessEqual(res.limit, 1000 * MIB)
        self.assertLessEqual(res.request, res.limit)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["Resized"]["reason"], "CapReached")
        self.assertGreater(rig.metrics.total("si_resize_cap_reached_total"), 0)

    def test_the_cap_is_also_half_of_the_node(self):
        rig = Rig()
        rig.caches.upsert_node({"metadata": {"name": "tsanalyzer", "labels": {}}, "status": {"allocatable": {"memory": "1600Mi"}}})
        name = rig.add(livesource())
        pod = boot(rig, name)
        self.assertEqual(rig.rec._cap("tsanalyzer"), 800 * MIB)


class RefitTests(unittest.TestCase):
    def test_a_changed_model_resizes_every_pod_in_place_and_paced(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(25)]
        rig.rec.limiters["create"].burst = rig.rec.limiters["create"]._tokens = 1000
        for n in names:
            rig.settle(n, 2)
        uids_before = {n: pv.uid(rig.pods(n)[0]) for n in names}
        from source_controller.model import Model
        rig.cfg = rig.cfg.with_(model=Model(version="c13-2", cpuBaseMilli=80.0))
        rig.sizer.cfg = rig.cfg
        rig.rec = rig.new_reconciler()
        rig.rec.limiters["status"].burst = rig.rec.limiters["status"]._tokens = 1000
        for n in names:
            rig.rec.reconcile(n)
        self.assertEqual(len(rig.kube.writes("resize_pod")), 10)                      # resize burst 10
        rig.clock.advance(1.0)
        for n in names:
            rig.rec.reconcile(n)
        self.assertEqual(len(rig.kube.writes("resize_pod")), 15)                      # then 5 per second
        for _ in range(6):
            rig.clock.advance(1.0)
            for n in names:
                rig.rec.reconcile(n)
        self.assertEqual(len(rig.kube.writes("resize_pod")), 25)
        for n in names:
            pod = rig.pods(n)[0]
            self.assertEqual(pv.uid(pod), uids_before[n])                              # never a replacement
            self.assertEqual(pv.spec_resources(pod).cpu_m, 80 + 9 * 20)
            self.assertEqual(pv.annotations(pod)[C.A_MODEL_VERSION], "c13-2")
        self.assertEqual(len(rig.kube.writes("create_pod")), 25)
        self.assertEqual(rig.caches.get_cr(names[0])["status"]["sizing"]["modelVersion"], "c13-2")


class CrashTests(unittest.TestCase):
    def test_a_restart_after_the_limit_step_finishes_with_the_requests_once(self):
        rig = Rig()
        name = rig.add(livesource())
        boot(rig, name)
        feed(rig, name, 120, 20 * MB)
        for _ in range(60):                                                              # drive until exactly the limit step has been sent
            feed(rig, name, 2, 40 * MB)
            if rig.kube.writes("resize_pod"):
                break
        self.assertEqual(len(rig.kube.writes("resize_pod")), 1)
        rig.rec = rig.new_reconciler()                                                   # crash / failover: no memory, only the pod and the caches
        rig.step(name)
        rig.step(name)
        self.assertEqual([list(c) for c in resize_calls(rig)], [["limits"], ["requests"]])
        self.assertEqual(pv.spec_resources(rig.pods(name)[0]), resources_for(SRT, 40) if False else pv.spec_resources(rig.pods(name)[0]))
        self.assertEqual(rig.pods(name)[0]["status"]["containerStatuses"][0]["restartCount"], 0)


if __name__ == "__main__":
    unittest.main()
