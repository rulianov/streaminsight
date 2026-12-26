"""Reconcile against a fake API: one pod per CR, edits, make-before-break, record flip, listener ports, status, idempotence (design 3, gates G1-G3, G10-G13)."""
from __future__ import annotations

import copy
import json
import unittest

from source_controller import consts as C
from source_controller import podview as pv
from source_controller.kube import Conflict

from .fakes import IMAGE, Rig, livesource, NS


def uids(rig, name):
    return sorted(pv.uid(p) for p in rig.pods(name))


class CreateTests(unittest.TestCase):
    def test_enabled_cr_gets_exactly_one_pod_disabled_none(self):
        rig = Rig()
        a = rig.add(livesource("ls-a-1", "a"))
        b = rig.add(livesource("ls-b-1", "b", enabled=False))
        rig.step(a), rig.step(b)
        rig.step(a), rig.step(b)
        self.assertEqual((len(rig.pods(a)), len(rig.pods(b))), (1, 0))
        self.assertEqual(rig.caches.get_cr(b)["status"]["phase"], "Disabled")
        pod = rig.pods(a)[0]
        self.assertEqual(pv.labels(pod)[C.L_MANAGED_BY], "source-controller")
        owner = pod["metadata"]["ownerReferences"][0]
        self.assertEqual((owner["kind"], owner["controller"], owner["blockOwnerDeletion"], owner["uid"]), ("LiveSource", True, True, "cr-ls-a-1"))
        self.assertNotIn("streaminsight.io/fixture", pv.labels(pod))

    def test_pod_spec_resize_policy_env_and_active_file(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.step(name)
        pod = rig.pods(name)[0]
        main = pv.container(pod)
        self.assertEqual({r["resourceName"]: r["restartPolicy"] for r in main["resizePolicy"]}, {"cpu": "NotRequired", "memory": "NotRequired"})
        env = {e["name"]: e.get("value") for e in main["env"]}
        self.assertEqual((env["PROBE_SHADOW"], env["PROBE_ACTIVE"]), ("true", "true"))
        items = pod["spec"]["volumes"][0]["projected"]["sources"][0]["downwardAPI"]["items"]
        self.assertIn("active", [i["path"] for i in items])
        self.assertEqual(main["image"], IMAGE)
        self.assertNotIn("limits", {k: v for k, v in main["resources"].items() if "cpu" in v})
        self.assertEqual(pod["metadata"]["annotations"][C.A_SIZED_BASIS], "default")

    def test_default_sizing_and_bases(self):
        for kwargs, expected in (({}, (20, "default")), ({"expected": 35_000_000}, (35, "spec")), ({"expected": 20_001_500}, (20, "spec"))):
            rig = Rig()
            name = rig.add(livesource(**kwargs))
            rig.step(name)
            ann = pv.annotations(rig.pods(name)[0])
            self.assertEqual((int(ann[C.A_SIZED_BPS]) // 1_000_000, ann[C.A_SIZED_BASIS]), expected, kwargs)
        rig = Rig()                                              # a replaced pod of a measured source keeps `measured`
        cr = livesource()
        cr["status"] = {"measured": {"bitrateBps": 38_000_000, "peakBitrateBps": 41_000_000}}
        name = rig.add(cr)
        rig.step(name)
        ann = pv.annotations(rig.pods(name)[0])
        self.assertEqual((ann[C.A_SIZED_BPS], ann[C.A_SIZED_BASIS]), ("45000000", "measured"))

    def test_legacy_bitrate_basis(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.kv.put(False, name, {"status": "running", "metrics": {"bitrate_bps": 12e6}})          # legacy bridge entry: no pod_uid, no engine_hint
        rig.step(name)
        ann = pv.annotations(rig.pods(name)[0])
        self.assertEqual((ann[C.A_SIZED_BPS], ann[C.A_SIZED_BASIS]), ("15000000", "legacy"))

    def test_engine_and_shadow_decide_whether_a_pod_exists(self):
        cases = [("legacy", None, 1), ("legacy", "false", 0), ("probe", "false", 1), ("probe", "true", 1)]
        for engine, shadow, expected in cases:
            rig = Rig()
            name = rig.add(livesource(engine=engine, shadow=shadow))
            rig.step(name)
            self.assertEqual(len(rig.pods(name)), expected, (engine, shadow))

    def test_the_shadow_default_is_configurable(self):
        rig = Rig(shadow_default=False)
        name = rig.add(livesource(engine="legacy"))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 0)

    def test_create_conflict_is_retried_not_an_error(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.kube.fail_create = Conflict("AlreadyExists")
        self.assertEqual(rig.step(name), 5.0)
        self.assertEqual(len(rig.pods(name)), 0)

    def test_a_foreign_pod_of_the_same_name_is_not_adopted(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.kube.pods["probe-ls-la-0123456789"] = {"metadata": {"name": "probe-ls-la-0123456789", "uid": "x", "labels": {"streaminsight.io/fixture": "cycle12"}}, "spec": {}}
        self.assertEqual(rig.step(name, start=False), 5.0)       # AlreadyExists -> look again; the fixture pod is untouched
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["ConfigValid"]["reason"], "ForeignPod")
        self.assertIn("probe-ls-la-0123456789", rig.kube.pods)
        self.assertEqual(rig.kube.writes("delete_pod"), [])

    def test_terminated_pod_is_recreated(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name)
        first = uids(rig, name)
        rig.kube.kill("probe-ls-la-0123456789", "Failed")
        rig.settle(name, 4)
        self.assertEqual(len(rig.pods(name)), 1)
        self.assertNotEqual(uids(rig, name), first)

    def test_cr_deleted_cleans_the_in_memory_state(self):
        rig = Rig()
        name = rig.add(livesource(url="srt://:9000?mode=listener", mode="listener"))
        rig.step(name)
        self.assertIsNotNone(rig.rec.ports.current(name))
        rig.caches.delete_cr(name)
        self.assertIsNone(rig.rec.reconcile(name))
        self.assertIsNone(rig.rec.ports.current(name))
        self.assertNotIn(name, rig.sizer.tracks)


class ClassTests(unittest.TestCase):
    def test_multicast_gets_host_network_and_the_media_node_selector(self):
        rig = Rig()
        name = rig.add(livesource("ls-hbo-1", "hbo", url="udp://239.1.1.10:5000", interface="bond0"))
        rig.step(name)
        pod = rig.pods(name)[0]
        self.assertEqual((pod["spec"]["hostNetwork"], pod["spec"]["nodeSelector"]["streaminsight.io/if-media"]), (True, "bond0"))
        self.assertNotIn("ports", pv.container(pod))
        self.assertEqual(pv.labels(pod)[C.L_CLASS], "multicast-host")
        self.assertEqual(pv.annotations(pod)[C.A_SIZED_BASIS], "default")
        self.assertEqual(pv.container(pod)["resources"]["requests"]["memory"], "234Mi")      # no SRT tool

    def test_a_multicast_cr_with_no_labelled_node_is_unschedulable_with_a_reason(self):
        rig = Rig()
        rig.caches.nodes.clear()
        name = rig.add(livesource("ls-x-1", "x", url="udp://239.1.1.10:5000", interface="bond9"))
        rig.step(name, start=False)
        status = rig.caches.get_cr(name)["status"]
        conds = {c["type"]: c for c in status["conditions"]}
        self.assertEqual(conds["ConfigValid"]["reason"], "NoMulticastNode")
        self.assertIn("bond9", conds["ConfigValid"]["message"])
        pod = rig.pods(name)[0]                                       # still created: the scheduler reports the real reason
        self.assertEqual(pv.annotations(pod)[C.A_ACTIVE], "true")

    def test_unschedulable_pod_status_carries_the_scheduler_message(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.step(name, start=False)
        rig.step(name, start=False)
        status = rig.caches.get_cr(name)["status"]
        self.assertEqual(status["phase"], "Unschedulable")
        self.assertIn("0/1 nodes are available", status["reason"])
        conds = {c["type"]: c for c in status["conditions"]}
        self.assertEqual((conds["Scheduled"]["status"], conds["Scheduled"]["reason"]), ("False", "Unschedulable"))
        self.assertTrue(any(e["reason"] == "Unschedulable" for e in rig.kube.events))

    def test_unsupported_scheme_is_config_invalid_without_a_pod(self):
        rig = Rig()
        name = rig.add(livesource(url="rtmp://x/y"))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 0)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual((conds["ConfigValid"]["status"], conds["ConfigValid"]["reason"]), ("False", "Unsupported"))

    def test_two_listener_sources_never_share_node_and_port(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-l{i}-1", f"l{i}", url=f"srt://:{9000 + i}?mode=listener", mode="listener")) for i in range(6)]
        for n in names:
            rig.step(n)
        taken = set()
        for n in names:
            pod = rig.pods(n)[0]
            port = int(pv.annotations(pod)[C.A_LISTEN_PORT])
            node = pod["spec"]["nodeSelector"]["kubernetes.io/hostname"]
            self.assertNotIn((node, port), taken)
            taken.add((node, port))
            self.assertEqual(pv.container(pod)["ports"], [{"containerPort": port, "protocol": "UDP"}])
            self.assertIn(f":{port}?mode=listener", json.loads(pv.annotations(pod)[C.A_SPEC])["url"])      # the pod-local spec carries the allocated port
            self.assertTrue(pod["spec"]["hostNetwork"])
        rig.step(names[0])
        self.assertEqual(rig.caches.get_cr(names[0])["status"]["listenAddress"], f"192.0.2.105:{pv.annotations(rig.pods(names[0])[0])[C.A_LISTEN_PORT]}")

    def test_listener_without_a_labelled_node_stays_pending_with_a_reason(self):
        rig = Rig()
        rig.caches.nodes.clear()
        name = rig.add(livesource(url="srt://:9000?mode=listener", mode="listener"))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 0)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual(conds["ConfigValid"]["reason"], "NoListenerNode")


class EditTests(unittest.TestCase):
    def run_to_running(self, rig, name):
        rig.settle(name, 3)
        pod = rig.pods(name)[0]
        rig.kv_state(name, pod)
        rig.step(name)
        return pod

    def test_position_only_edit_changes_no_pod(self):
        rig = Rig()
        name = rig.add(livesource())
        pod = self.run_to_running(rig, name)
        before = uids(rig, name)
        rig.edit(name, lambda cr: cr["spec"].update(position=9))
        rig.step(name)
        after = rig.pods(name)
        self.assertEqual(uids(rig, name), before)
        self.assertEqual(json.loads(pv.annotations(after[0])[C.A_SPEC])["position"], 9)
        self.assertEqual(pv.annotations(after[0])[C.A_SPEC_GENERATION], "2")
        self.assertEqual(rig.kube.writes("create_pod").__len__(), 1)

    def test_spec_edit_replaces_make_before_break(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.run_to_running(rig, name)
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        pods = rig.pods(name)
        self.assertEqual(len(pods), 2)                                    # the old one keeps receiving
        new = next(p for p in pods if pv.uid(p) != pv.uid(old))
        self.assertEqual((pv.annotations(new)[C.A_ACTIVE], pv.annotations(old).get(C.A_ACTIVE)), ("false", "true"))
        self.assertEqual(rig.messenger.calls, [])                          # nothing moved before the new pod reports running
        rig.step(name)
        self.assertEqual(rig.messenger.calls, [])
        rig.kv_state(name, new)
        rig.step(name)
        self.assertEqual([(c[0], c[1]) for c in rig.messenger.calls], [(pv.uid(new), True), (pv.uid(old), False)])      # new first, then the old stands down
        self.assertEqual(uids(rig, name), [pv.uid(new)])
        self.assertEqual(pv.annotations(rig.pods(name)[0])[C.A_ACTIVE], "true")
        self.assertNotEqual(pv.name(new), pv.name(old))

    def test_the_replacement_inherits_the_sizing_of_the_old_pod(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.run_to_running(rig, name)
        rig.kube.patch_pod(NS, pv.name(old), {"metadata": {"annotations": {C.A_SIZED_BPS: "40000000", C.A_SIZED_BASIS: "measured"}}})
        rig.edit(name, lambda cr: cr["spec"].update(displayName="renamed"))
        rig.step(name)
        new = next(p for p in rig.pods(name) if pv.uid(p) != pv.uid(old))
        self.assertEqual((pv.annotations(new)[C.A_SIZED_BPS], pv.annotations(new)[C.A_SIZED_BASIS]), ("40000000", "measured"))

    def test_a_replacement_that_never_runs_is_deleted_and_the_old_pod_kept(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.run_to_running(rig, name)
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        rig.clock.advance(rig.cfg.replace_pending_timeout_s + 1)       # never became ready
        rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(old)])
        self.assertEqual(rig.messenger.calls, [])
        delay = rig.step(name)                                             # backing off, not hammering
        self.assertEqual(len(rig.pods(name)), 1)
        self.assertGreater(delay or 0, 100)

    def test_an_old_pod_with_old_settings_is_reported_and_no_pause_without_a_pod(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.run_to_running(rig, name)
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        rig.clock.advance(rig.cfg.replace_pending_timeout_s + 1)
        rig.step(name)
        rig.step(name)
        status = rig.caches.get_cr(name)["status"]
        self.assertTrue(status["reason"].startswith(C.NOT_IN_EFFECT), status["reason"])
        rig.kube.delete_pod(NS, pv.name(old), uid=pv.uid(old))
        rig.step(name)
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 1)                           # at once, not after replace_backoff_s

    def test_nats_down_blocks_the_promotion_and_retries(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.run_to_running(rig, name)
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        new = next(p for p in rig.pods(name) if pv.uid(p) != pv.uid(old))
        rig.kv_state(name, new)
        rig.messenger.ok = False
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 2)                           # the old pod is NOT deleted without the new one answering
        rig.messenger.ok = True
        rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(new)])

    def test_listener_is_break_before_make(self):
        rig = Rig()
        name = rig.add(livesource(url="srt://:9000?mode=listener", mode="listener"))
        old = self.run_to_running(rig, name)
        port = pv.annotations(old)[C.A_LISTEN_PORT]
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        self.assertEqual(rig.pods(name), [])                               # deleted first (no second pod on the exclusive port)
        rig.step(name)
        new = rig.pods(name)[0]
        self.assertEqual(pv.annotations(new)[C.A_LISTEN_PORT], port)       # the same address again
        self.assertEqual(pv.annotations(new)[C.A_ACTIVE], "true")

    def test_edit_during_a_replacement_drops_the_superseded_pod(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.run_to_running(rig, name)
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=45))
        rig.step(name)
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 2)                           # a fresh replacement for the newest spec
        from source_controller.podspec import template_hash
        spec = rig.caches.get_cr(name)["spec"]
        newest = [p for p in rig.pods(name) if pv.annotations(p)[C.A_TEMPLATE_HASH] == template_hash(spec, "cni", False)]
        self.assertEqual(len(newest), 1)                                    # the pod of the intermediate spec is gone


class RecordFlipTests(unittest.TestCase):
    def test_record_probe_replaces_make_before_break_with_shadow_off(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        old = rig.pods(name)[0]
        rig.kv_state(name, old)
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_RECORD: "probe"}))
        rig.step(name)
        new = next(p for p in rig.pods(name) if pv.uid(p) != pv.uid(old))
        env = {e["name"]: e.get("value") for e in pv.container(new)["env"]}
        self.assertEqual((env["PROBE_SHADOW"], env["PROBE_ACTIVE"]), ("false", "false"))
        rig.kv_state(name, new, shadow=False)                               # SOURCE_STATE (primary bucket)
        rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(new)])
        self.assertEqual([c[1] for c in rig.messenger.calls], [True, False])      # exactly one pod answers at every instant

    def test_record_probe_with_engine_legacy_is_invalid_and_changes_nothing(self):
        rig = Rig()
        name = rig.add(livesource(engine="legacy", shadow="true"))
        rig.settle(name, 3)
        before = uids(rig, name)
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_RECORD: "probe"}))
        rig.step(name)
        rig.step(name)
        self.assertEqual(uids(rig, name), before)
        conds = {c["type"]: c for c in rig.caches.get_cr(name)["status"]["conditions"]}
        self.assertEqual((conds["ConfigValid"]["status"], conds["ConfigValid"]["reason"]), ("False", "RecordNeedsEngineProbe"))
        env = {e["name"]: e.get("value") for e in pv.container(rig.pods(name)[0])["env"]}
        self.assertEqual(env["PROBE_SHADOW"], "true")

    def test_engine_flip_never_restarts_a_pod(self):
        rig = Rig()
        name = rig.add(livesource(engine="legacy"))
        rig.settle(name, 3)
        before = uids(rig, name)
        for engine in ("probe", "legacy", "probe"):
            rig.edit(name, lambda cr, e=engine: cr["metadata"]["annotations"].update({C.A_ENGINE: e}))
            rig.settle(name, 2)
            self.assertEqual(uids(rig, name), before, engine)

    def test_shadow_off_flip_back_waits_for_the_grace_period_and_a_running_recording(self):
        rig = Rig()
        name = rig.add(livesource(engine="probe", shadow="false"))
        rig.settle(name, 3)
        pod = rig.pods(name)[0]
        rig.kv_state(name, pod, recording=True)
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_ENGINE: "legacy"}))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 1)                            # inside the grace period
        rig.clock.advance(rig.cfg.flip_back_grace_s + 1)
        rig.kv_state(name, pod, recording=True)
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 1)                            # a recording is running: still deferred
        rig.kv_state(name, pod, recording=False)
        rig.clock.advance(31)
        rig.kv_state(name, pod, recording=False)
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 0)

    def test_disabling_a_cr_deletes_at_once(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        rig.edit(name, lambda cr: cr["spec"].update(enabled=False))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 0)
        self.assertEqual(rig.caches.get_cr(name)["status"]["phase"], "Disabled")


class RolloutTests(unittest.TestCase):
    def test_image_change_is_paced_by_the_rollout_gate(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(20)]
        for n in names:
            rig.settle(n, 2)
        rig.caches.set_rollout({"metadata": {"name": "default"}, "spec": {"image": IMAGE.replace("1.1.0", "1.2.0")}})
        for n in names:
            rig.step(n)
        replacing = [n for n in names if len(rig.pods(n)) == 2]
        self.assertEqual(len(replacing), 1)                                  # 5 % of 20 sources, at least one
        for n in names:
            if n not in replacing:
                self.assertEqual(len(rig.pods(n)), 1)

    def test_spec_edit_is_not_paced(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(20)]
        for n in names:
            rig.settle(n, 2)
        for n in names:
            rig.edit(n, lambda cr: cr["spec"].update(captureSeconds=45))
            rig.step(n)
        self.assertTrue(all(len(rig.pods(n)) == 2 for n in names))

    def test_paused_rollout_grants_nothing_and_rollback_uses_the_same_path(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 2)
        new_image = IMAGE.replace("1.1.0", "1.2.0")
        rig.caches.set_rollout({"metadata": {"name": "default"}, "spec": {"image": new_image, "paused": True}})
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 1)
        rig.caches.set_rollout({"metadata": {"name": "default"}, "spec": {"image": new_image}})
        rig.step(name)
        new = next(p for p in rig.pods(name) if pv.container(p)["image"] == new_image)
        rig.kv_state(name, new)
        rig.step(name)
        self.assertEqual([pv.container(p)["image"] for p in rig.pods(name)], [new_image])
        rig.caches.set_rollout({"metadata": {"name": "default"}, "spec": {"image": IMAGE}})                 # rollback: the previous image again
        rig.step(name)
        back = next(p for p in rig.pods(name) if pv.container(p)["image"] == IMAGE)
        rig.kv_state(name, back)
        rig.step(name)
        self.assertEqual([pv.container(p)["image"] for p in rig.pods(name)], [IMAGE])

    def test_rollout_status(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(4)]
        for n in names:
            rig.settle(n, 2)
        rig.caches.set_rollout({"metadata": {"name": "default"}, "spec": {"image": IMAGE}})
        self.assertEqual(rig.rec.rollout_status(), {"phase": "Complete", "updated": 4, "total": 4, "failed": 0})


class StatusTests(unittest.TestCase):
    def test_running_status_fields(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        status = rig.caches.get_cr(name)["status"]
        self.assertEqual((status["phase"], status["podName"], status["nodeName"], status["probeClass"], status["image"], status["observedGeneration"]),
                         ("Running", "probe-ls-la-0123456789", "tsanalyzer", "cni", IMAGE, 1))
        sizing = status["sizing"]
        self.assertEqual((sizing["bitrateBps"], sizing["basis"], sizing["cpu"], sizing["memoryRequest"], sizing["memoryLimit"], sizing["applied"], sizing["modelVersion"]),
                         (20_000_000, "default", "255m", "244Mi", "756Mi", True, "c13-1"))
        conds = {c["type"]: c["status"] for c in status["conditions"]}
        self.assertEqual(conds, {"Scheduled": "True", "Resized": "True", "MemoryHeadroom": "True", "ConfigValid": "True"})

    def test_no_second_write_when_nothing_changed(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(5)]
        for n in names:
            rig.settle(n, 4)
        rig.kube.calls.clear()
        for _ in range(3):
            for n in names:
                rig.rec.reconcile(n)
        self.assertEqual(rig.kube.calls, [])                                    # a full resync with nothing changed makes 0 writes (G8, G14)

    def test_a_new_operator_instance_finishes_where_the_old_one_stopped(self):
        rig = Rig()
        name = rig.add(livesource())
        old = rig.pods(name)[0] if rig.pods(name) else None
        rig.settle(name, 3)
        old = rig.pods(name)[0]
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)                                                          # crash here, mid make-before-break
        rig.rec = rig.new_reconciler()                                          # fresh process: no memory, only the caches
        new = next(p for p in rig.pods(name) if pv.uid(p) != pv.uid(old))
        rig.kv_state(name, new)
        rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(new)])
        self.assertEqual(len(rig.kube.writes("create_pod")), 2)                  # exactly one replacement, no duplicates

    def test_crash_after_the_active_annotation_resumes_the_promotion(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.settle(name, 3)
        old = rig.pods(name)[0]
        rig.edit(name, lambda cr: cr["spec"].update(captureSeconds=30))
        rig.step(name)
        new = next(p for p in rig.pods(name) if pv.uid(p) != pv.uid(old))
        rig.kube.patch_pod(NS, pv.name(new), {"metadata": {"annotations": {C.A_ACTIVE: "true"}}})       # the previous leader got this far
        rig.rec = rig.new_reconciler()
        rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(new)])
        self.assertEqual([(c[1]) for c in rig.messenger.calls], [True, False])

    def test_events_are_rate_limited_per_cr_and_reason(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.step(name, start=False)
        for _ in range(5):
            rig.rec.reconcile(name)
        self.assertEqual(sum(1 for e in rig.kube.events if e["reason"] == "Unschedulable"), 1)


class RateLimitTests(unittest.TestCase):
    def test_creates_follow_the_token_bucket(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(60)]
        delays = [rig.rec.reconcile(n) for n in names]
        self.assertEqual(len(rig.kube.writes("create_pod")), 20)                # burst 20, then wait
        self.assertTrue(all(d is not None and d > 0 for d in delays[20:]))
        rig.clock.advance(1.0)                                                  # 10 per second
        for n in names:
            rig.rec.reconcile(n)
        self.assertEqual(len(rig.kube.writes("create_pod")), 30)

    def test_status_patches_are_limited_too(self):
        rig = Rig()
        names = [rig.add(livesource(f"ls-s{i}-1", f"s{i}")) for i in range(100)]
        rig.rec.limiters["create"].burst = rig.rec.limiters["create"]._tokens = 1000
        for n in names:
            rig.rec.reconcile(n)
        self.assertLessEqual(len(rig.kube.writes("patch_status")), 40)           # burst 40


if __name__ == "__main__":
    unittest.main()
