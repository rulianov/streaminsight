"""The cycle 12 fixture without a cluster: classification, refusals, resource model (design 9.3), the rendered Pod (design 9.2), plan/apply.

    python -m unittest tests.cycle12.test_fixture        (from the repository root; needs PyYAML)
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec_ = importlib.util.spec_from_file_location("cycle12_fixture", ROOT / "tests" / "cycle12" / "fixture" / "fixture.py")
fixture = importlib.util.module_from_spec(spec_)
spec_.loader.exec_module(fixture)                                    # type: ignore[union-attr]

IMAGE = "123.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker:1.0.0-abc1234"


def cr(source_id="la", url="udp://239.1.1.1:5000", interface="bond0", capture_seconds=60, generation=3, **spec_extra):
    import hashlib
    import re
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", source_id.lower())).strip("-")[:40].strip("-")
    name = f"ls-{slug + '-' if slug else ''}{hashlib.sha256(source_id.encode()).hexdigest()[:10]}"
    return {"metadata": {"name": name, "uid": f"uid-{source_id}", "generation": generation, "resourceVersion": "10"},
            "spec": {"sourceId": source_id, "displayName": source_id.upper(), "url": url, "interface": interface, "enabled": True,
                     "expectedBitrateBps": 0, "captureSeconds": capture_seconds, "limits": {}, "link": {"mode": "caller"}, **spec_extra}}


class ClassifyTests(unittest.TestCase):
    def test_classes(self):
        self.assertEqual(fixture.classify(cr()["spec"]), "multicast-host")
        self.assertEqual(fixture.classify(cr(url="rtp://232.5.5.5:9000")["spec"]), "multicast-host")
        self.assertEqual(fixture.classify(cr(url="srt://10.0.0.1:9000", interface="ens192")["spec"]), "cni")         # interface ignored by SRT/RIST (F12-2)
        self.assertEqual(fixture.classify(cr(url="rist://10.0.0.1:8000", interface="")["spec"]), "cni")

    def test_refusals(self):
        for item, text in ((cr(url="udp://10.1.1.1:5000"), "unicast UDP"), (cr(interface=""), "without an interface"),
                           (cr(url="srt://:9000", link={"mode": "listener"}), "listener mode"), (cr(url="http://x"), "unsupported scheme"),
                           (cr(url="udp://example.com:5000"), "IPv4 literal")):
            with self.assertRaises(fixture.Refused) as caught:
                fixture.classify(item["spec"])
            self.assertIn(text, str(caught.exception))


class ResourceTests(unittest.TestCase):
    def test_the_design_table(self):
        # design 9.3: CPU 30m + 7m x Mb/s; memory 100 + captureSeconds x Mb/s / 8 (+15 SRT/RIST tool) + 40 supervisor; limit + 512
        table = [("udp://239.1.1.1:1", 50, "380m", "515Mi"), ("udp://239.1.1.1:1", 35, "275m", "403Mi"), ("udp://239.1.1.1:1", 20, "170m", "290Mi"),
                 ("srt://h:1", 20, "170m", "305Mi"), ("udp://239.1.1.1:1", 10, "100m", "215Mi"), ("srt://h:1", 10, "100m", "230Mi"),
                 ("rist://h:1", 10, "100m", "230Mi")]
        for url, mbps, cpu, memory in table:
            got = fixture.resources(cr(url=url)["spec"], mbps)
            self.assertEqual((got["cpu"], got["memory_request"]), (cpu, memory), (url, mbps))
            self.assertEqual(got["memory_limit"], f"{int(memory[:-2]) + 512}Mi")

    def test_bitrate_choice(self):
        self.assertEqual(fixture.choose_mbps({"expectedBitrateBps": 8_000_000}, 50e6), 8.0)
        self.assertEqual(fixture.choose_mbps({"expectedBitrateBps": 0}, 6e6), 10)                # 6 Mb/s measured -> 10
        self.assertEqual(fixture.choose_mbps({}, 32e6), 35)
        self.assertEqual(fixture.choose_mbps({}, 49.9e6), 50)
        self.assertEqual(fixture.choose_mbps({}, 0.3e6), 5)
        self.assertEqual(fixture.choose_mbps({}, None), 20)
        self.assertEqual(fixture.choose_mbps({}, 0), 20)

    def test_disk_ring_moves_the_buffer_out_of_memory(self):
        spec = cr(url="srt://c12-gen-srt.streaminsight-ingest.svc:9000", capture_seconds=30, ringBuffer="disk")["spec"]
        memory = fixture.resources({**spec, "ringBuffer": "memory"}, 5)
        disk = fixture.resources(spec, 5, disk_ring=True)
        self.assertLess(int(disk["memory_request"][:-2]), int(memory["memory_request"][:-2]))
        # 1.25 x (30 s x 5 Mb/s / 8 + one 4 s segment) + 64 MiB
        self.assertEqual(disk["ring_size"], "91Mi")


class RenderTests(unittest.TestCase):
    def pod(self, **kw):
        item = cr(**kw)
        return fixture.render(item, IMAGE, "1.0.0-abc1234", 20.0), item

    def test_multicast_host_pod(self):
        pod, item = self.pod()
        spec = pod["spec"]
        self.assertEqual(pod["metadata"]["name"], "probe-" + item["metadata"]["name"])
        self.assertTrue(spec["hostNetwork"] and spec["dnsPolicy"] == "ClusterFirstWithHostNet")
        self.assertEqual(spec["nodeSelector"], {"streaminsight.io/multicast": "true", "streaminsight.io/if-media": "bond0"})
        container = spec["containers"][0]
        self.assertNotIn("ports", container)                         # no containerPort: with hostNetwork it would become a hostPort (plan 8.3)
        self.assertEqual(pod["metadata"]["labels"]["streaminsight.io/probe-class"], "multicast-host")

    def test_cni_pod_has_no_host_network_and_no_node_selector(self):
        pod, _ = self.pod(url="srt://10.0.0.1:9000", interface="ens192")
        for key in ("hostNetwork", "dnsPolicy", "nodeSelector"):
            self.assertNotIn(key, pod["spec"])
        self.assertEqual(pod["metadata"]["labels"]["streaminsight.io/probe-class"], "cni")

    def test_normative_fields(self):
        pod, item = self.pod()
        meta, spec = pod["metadata"], pod["spec"]
        self.assertEqual(meta["namespace"], "streaminsight-ingest")
        self.assertEqual(json.loads(meta["annotations"]["streaminsight.io/spec"]), item["spec"])
        self.assertEqual((meta["annotations"]["streaminsight.io/source-name"], meta["annotations"]["streaminsight.io/spec-generation"]),
                         (item["metadata"]["name"], "3"))
        self.assertEqual(meta["labels"]["streaminsight.io/fixture"], "cycle12")
        self.assertEqual(meta["labels"]["streaminsight.io/source-key"], fixture.source_key("la"))
        self.assertEqual(meta["ownerReferences"], [{"apiVersion": "streaminsight.io/v1alpha1", "kind": "LiveSource", "name": item["metadata"]["name"],
                                                    "uid": "uid-la", "controller": False, "blockOwnerDeletion": False}])
        self.assertEqual((spec["restartPolicy"], spec["priorityClassName"], spec["terminationGracePeriodSeconds"]), ("Always", "si-probe", 90))
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertEqual((spec["serviceAccountName"], spec["enableServiceLinks"]), ("probe-worker", False))
        self.assertEqual(spec["securityContext"], {"runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001, "fsGroupChangePolicy": "OnRootMismatch", "runAsNonRoot": True,
                                                   "seccompProfile": {"type": "RuntimeDefault"}, "appArmorProfile": {"type": "Unconfined"}})
        self.assertEqual({(t["key"], t["tolerationSeconds"]) for t in spec["tolerations"]},
                         {("node.kubernetes.io/unreachable", 30), ("node.kubernetes.io/not-ready", 30)})
        c = spec["containers"][0]
        self.assertEqual(len(spec["containers"]), 1)
        self.assertEqual(c["image"], IMAGE)
        self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}})
        self.assertEqual(c["envFrom"], [{"configMapRef": {"name": "probe-worker-settings"}}])
        self.assertEqual({e["name"]: e["valueFrom"]["fieldRef"]["fieldPath"] for e in c["env"]},
                         {"PROBE_SOURCE_NAME": "metadata.annotations['streaminsight.io/source-name']", "POD_NAME": "metadata.name",
                          "POD_UID": "metadata.uid", "NODE_NAME": "spec.nodeName"})
        self.assertEqual(c["resources"], {"requests": {"cpu": "170m", "memory": "290Mi"}, "limits": {"memory": "802Mi"}})     # no CPU limit
        self.assertNotIn("readinessProbe", c)
        probe = c["livenessProbe"]["exec"]["command"][-1]
        self.assertIn("/run/si-probe/heartbeat", probe)
        self.assertEqual({k: c["livenessProbe"][k] for k in ("initialDelaySeconds", "periodSeconds", "timeoutSeconds", "failureThreshold")},
                         {"initialDelaySeconds": 30, "periodSeconds": 30, "timeoutSeconds": 5, "failureThreshold": 2})
        mounts = {m["name"]: m for m in c["volumeMounts"]}
        self.assertEqual(mounts["captures"], {"name": "captures", "mountPath": "/var/lib/streamscope/captures", "subPath": "captures"})
        self.assertEqual(mounts["slots"]["mountPath"], "/var/lib/streamscope/captures/.thumbnail-slots")
        self.assertEqual(mounts["config"], {"name": "config", "mountPath": "/etc/si-probe", "readOnly": True})
        volumes = {v["name"]: v for v in spec["volumes"]}
        self.assertEqual(volumes["slots"]["hostPath"], {"path": "/var/lib/streaminsight/thumbnail-slots", "type": "Directory"})
        self.assertEqual(volumes["run"]["emptyDir"], {"medium": "Memory", "sizeLimit": "1Mi"})
        self.assertEqual(volumes["captures"]["persistentVolumeClaim"], {"claimName": "si-media"})
        projected = volumes["config"]["projected"]
        self.assertEqual(projected["defaultMode"], 0o440)
        self.assertEqual(projected["sources"], [{"downwardAPI": {"items": [{"path": "spec.json", "fieldRef": {"fieldPath": "metadata.annotations['streaminsight.io/spec']"}}]}}])
        self.assertNotIn("ring", volumes)
        self.assertNotIn("@", json.dumps({k: v for k, v in pod.items() if k != "metadata"}))          # no unreplaced placeholder (annotations may hold '@' in URLs)
        self.assertNotIn("@NAME@", json.dumps(pod))

    def test_passphrase_goes_into_the_same_projected_volume_never_into_env(self):
        pod, item = self.pod(url="srt://10.0.0.1:9000", interface="", link={"mode": "caller", "passphraseSecretRef": {"name": "ls-x-pass"}})
        sources = {v["name"]: v for v in pod["spec"]["volumes"]}["config"]["projected"]["sources"]
        self.assertEqual(sources[1], {"secret": {"name": "ls-x-pass", "optional": False, "items": [{"key": "passphrase", "path": "passphrase"}]}})
        text = yaml_dump(pod)
        self.assertNotIn("passphrase\n  value", text)
        for env in pod["spec"]["containers"][0]["env"]:
            self.assertNotIn("PASSPHRASE", env["name"].upper())
        # the CR spec (annotation) holds the Secret NAME only
        self.assertEqual(json.loads(pod["metadata"]["annotations"]["streaminsight.io/spec"])["link"]["passphraseSecretRef"], {"name": "ls-x-pass"})

    def test_disk_ring_only_on_the_synthetic_source(self):
        with self.assertRaises(fixture.Refused):
            fixture.render(cr("SPORTS1-VVC", url="srt://10.0.0.1:9000", ringBuffer="disk"), IMAGE, "v", 5.0)
        pod = fixture.render(cr("SPORTS1-VVC", url="srt://10.0.0.1:9000", ringBuffer="disk"), IMAGE, "v", 5.0, allow_disk_ring=True)
        self.assertIn("ring", {v["name"] for v in pod["spec"]["volumes"]})
        pod = fixture.render(cr("c12-synth-srt", url="srt://c12-gen-srt.streaminsight-ingest.svc:9000", ringBuffer="disk", capture_seconds=30), IMAGE, "v", 5.0)
        ring = {v["name"]: v for v in pod["spec"]["volumes"]}["ring"]
        self.assertEqual(ring["emptyDir"]["sizeLimit"], "91Mi")
        self.assertIn({"name": "ring", "mountPath": "/var/lib/si-ring"}, pod["spec"]["containers"][0]["volumeMounts"])

    def test_pod_name_limit(self):
        self.assertEqual(len(fixture.pod_name("ls-" + "a" * 40 + "-0123456789")), 6 + 3 + 40 + 11)
        with self.assertRaises(fixture.Refused):
            fixture.pod_name("x" * 60)

    def test_the_chart_values_and_the_template_agree_on_the_names_they_share(self):
        import yaml
        values = yaml.safe_load((ROOT / "deploy" / "probe-worker" / "values.yaml").read_text())
        self.assertEqual(values["podTemplate"]["slotsHostDir"], "/var/lib/streaminsight/thumbnail-slots")
        self.assertEqual(values["priorityClassName"], "si-probe")
        self.assertEqual(values["settings"]["thumbnailSlots"], values["nodePrep"]["slots"])


def yaml_dump(doc):
    import yaml
    return yaml.safe_dump(doc)


class PlanTests(unittest.TestCase):
    def crs(self):
        return [cr("la"), cr("off", enabled=False), cr("uni", url="udp://10.1.1.1:1"), cr("SPORTS1-VVC", url="srt://10.0.0.1:9000", interface="ens192")]

    def test_plan_creates_skips_and_names_the_reason(self):
        actions = {a.cr: a for a in fixture.plan(self.crs(), [], IMAGE, "v", {"la": 10e6})}
        by_id = {}
        for item in self.crs():
            by_id[item["spec"]["sourceId"]] = actions[item["metadata"]["name"]]
        self.assertEqual(by_id["la"].action, "create")
        self.assertEqual(by_id["la"].pod["spec"]["containers"][0]["resources"]["requests"]["cpu"], "100m")      # measured 10 Mb/s
        self.assertEqual((by_id["off"].action, by_id["off"].reason), ("skip", "disabled"))
        self.assertEqual(by_id["uni"].action, "skip")
        self.assertIn("unicast UDP", by_id["uni"].reason)
        self.assertEqual(by_id["SPORTS1-VVC"].pod["metadata"]["labels"]["streaminsight.io/probe-class"], "cni")

    def test_keep_and_recreate_on_a_spec_change(self):
        item = cr("la")
        pod = fixture.render(item, IMAGE, "v", 20.0)
        self.assertEqual(fixture.plan([item], [pod], IMAGE, "v")[0].action, "keep")
        changed = cr("la", generation=4, captureSeconds=10)
        action = fixture.plan([changed], [pod], IMAGE, "v")[0]
        self.assertEqual(action.action, "recreate")
        self.assertIn("immutable", action.reason)

    def test_only_filter_accepts_cr_names_and_source_ids(self):
        items = self.crs()
        self.assertEqual([a.cr for a in fixture.plan(items, [], IMAGE, "v", only=["SPORTS1-VVC"])], [items[3]["metadata"]["name"]])
        self.assertEqual([a.cr for a in fixture.plan(items, [], IMAGE, "v", only=[items[0]["metadata"]["name"]])], [items[0]["metadata"]["name"]])


class ApplyTests(unittest.TestCase):
    def test_apply_deletes_before_recreating_and_uses_server_side_apply(self):
        calls = []

        def runner(cmd, input=None, capture_output=None, text=None):
            calls.append((cmd, input))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        item = cr("la")
        old = fixture.render(item, IMAGE, "v", 20.0)
        actions = fixture.plan([cr("la", generation=9), cr("SPORTS1-VVC", url="srt://10.0.0.1:9000")], [old], IMAGE, "v")
        fixture.apply(fixture.Kubectl(runner=runner), actions)
        verbs = [c[0][3:5] for c in calls]
        # CRs are processed in name order: ls-sports1-vvc (new) then ls-la (changed: delete first, then apply)
        self.assertEqual(verbs, [["apply", "--server-side"], ["delete", "pod"], ["apply", "--server-side"]])
        self.assertIn("--field-manager=cycle12-fixture", calls[2][0])
        self.assertEqual(calls[1][0][5], "probe-" + cr("la")["metadata"]["name"])
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c[0][:3] == ["kubectl", "-n", "streaminsight-ingest"] for c in calls))

    def test_dry_run_touches_nothing(self):
        calls = []
        fixture.apply(fixture.Kubectl(runner=lambda *a, **k: calls.append(a)), fixture.plan([cr("la")], [], IMAGE, "v"), dry_run=True)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
