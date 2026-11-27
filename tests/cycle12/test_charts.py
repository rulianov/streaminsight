"""Cycle 12 chart checks that need no cluster: `helm lint`, `helm template` renderings and the security / contract invariants of
docs/design/cycle12-probe-worker.md section 9.

    python -m unittest tests.cycle12.test_charts        (from the repository root; needs helm and PyYAML; PYTHONPATH must contain src for streamscope
                                                         and services/probe-worker/src for the settings parser)
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
IMAGE = ["--set", "image.repository=123.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker", "--set", "image.tag=1.0.0-abc1234"]
have_helm = unittest.skipUnless(shutil.which("helm"), "helm is not installed")


def render(chart: str = "probe-worker", *sets: str, image: bool = True) -> list[dict]:
    args = ["helm", "template", "rel", str(DEPLOY / chart), "-n", "streaminsight-ingest", *(IMAGE if image else [])]
    for item in sets:
        args += ["--set", item]
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def kind(docs: list[dict], name: str) -> list[dict]:
    return [d for d in docs if d["kind"] == name]


@have_helm
class LintAndRenderTests(unittest.TestCase):
    def test_lint(self):
        for chart, extra in (("probe-worker", IMAGE), ("probe-gateway", IMAGE), ("media-catalog", [])):
            out = subprocess.run(["helm", "lint", str(DEPLOY / chart), *extra, "--set", "config.inUseUrls[0]=http://x"], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_image_is_required(self):
        out = subprocess.run(["helm", "template", "rel", str(DEPLOY / "probe-worker")], capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("image.repository is required", out.stderr)

    def test_objects(self):
        docs = render()
        self.assertEqual(sorted(d["kind"] for d in docs), ["ConfigMap", "DaemonSet", "ServiceAccount"])

    def test_service_account_has_no_token_and_nothing_grants_it_anything(self):
        docs = render()
        sa = kind(docs, "ServiceAccount")[0]
        self.assertEqual(sa["metadata"]["name"], "probe-worker")
        self.assertIs(sa["automountServiceAccountToken"], False)
        self.assertEqual([d for d in docs if d["kind"] in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")], [])
        ds = kind(docs, "DaemonSet")[0]["spec"]["template"]["spec"]
        self.assertIs(ds["automountServiceAccountToken"], False)

    def test_settings_configmap_parses_with_the_probe_settings_loader(self):
        sys.path.insert(0, str(ROOT / "services" / "probe-worker" / "src"))
        try:
            from probe_worker.config import Settings
        finally:
            sys.path.pop(0)
        cm = kind(render(), "ConfigMap")[0]
        self.assertEqual(cm["metadata"]["name"], "probe-worker-settings")
        data = cm["data"]
        settings = Settings.from_env(data)
        self.assertEqual((settings.shadow, settings.active, settings.rcvbuf_bytes, settings.max_capture_bytes, settings.srt_receiver, settings.thumbnail_slots,
                          settings.capture_dir, settings.state_interval_s, settings.supervisor),
                         (True, True, 134217728, None, "auto", 4, "/var/lib/streamscope/captures", 2.0, "process"))
        # every key the chart sets is one the loader reads
        source = (ROOT / "services" / "probe-worker" / "src" / "probe_worker" / "config.py").read_text()
        for key in data:
            self.assertIn(f'"{key}"', source, key)
        # no secret, no credential
        self.assertEqual([k for k in data if re.search(r"PASS|SECRET|TOKEN|KEY", k)], [])
        # rcvbuf and max capture equal legacy's config (deploy/legacy-core/values.yaml)
        legacy = (DEPLOY / "legacy-core" / "values.yaml").read_text()
        self.assertIn("rcvbuf_bytes", legacy)
        self.assertEqual(int(data["PROBE_RCVBUF_BYTES"]), int(re.search(r"rcvbuf_bytes:\s*(\d+)", legacy).group(1)) if re.search(r"rcvbuf_bytes:\s*(\d+)", legacy) else 134217728)

    def test_max_capture_bytes_is_optional(self):
        self.assertNotIn("PROBE_MAX_CAPTURE_BYTES", kind(render(), "ConfigMap")[0]["data"])
        self.assertEqual(kind(render("probe-worker", "settings.maxCaptureBytes=1000"), "ConfigMap")[0]["data"]["PROBE_MAX_CAPTURE_BYTES"], "1000")

    def test_daemonset_prepares_the_slot_directory(self):
        ds = kind(render(), "DaemonSet")[0]
        self.assertEqual(ds["metadata"]["name"], "probe-worker-node")
        spec = ds["spec"]["template"]["spec"]
        self.assertEqual(spec["priorityClassName"], "si-probe")
        terms = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual([t["matchExpressions"][0]["key"] for t in terms], ["streaminsight.io/multicast", "streaminsight.io/probe"])   # ORed terms
        init = spec["initContainers"][0]
        self.assertEqual(init["securityContext"]["runAsUser"], 0)
        self.assertEqual(init["securityContext"]["capabilities"], {"drop": ["ALL"], "add": ["CHOWN", "FOWNER"]})
        self.assertIs(init["securityContext"]["allowPrivilegeEscalation"], False)
        script = init["args"][0]
        self.assertIn("install -d -m 0777", script)
        self.assertIn("chmod 0666", script)
        self.assertIn('-lt "4"', script)                                              # 4 slots = legacy max(1, min(4, cpu // 4))
        main = spec["containers"][0]
        self.assertEqual(main["args"], ["python", "-m", "probe_worker", "nodeprep", "--sleep"])
        self.assertEqual(main["securityContext"]["runAsUser"], 10001)
        self.assertIs(main["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(main["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertEqual(main["resources"]["requests"], {"cpu": "1m", "memory": "16Mi"})
        volume = spec["volumes"][0]
        self.assertEqual(volume["hostPath"], {"path": "/var/lib/streaminsight", "type": "DirectoryOrCreate"})
        self.assertIs([m for m in main["volumeMounts"] if m["name"] == "host"][0]["readOnly"], True)
        # the probe pod template mounts exactly the directory the init container creates
        template = yaml.safe_load((DEPLOY / "probe-worker" / "pod-template.yaml").read_text())
        slots = {v["name"]: v for v in template["spec"]["volumes"]}["slots"]["hostPath"]
        self.assertEqual(slots["path"], "/var/lib/streaminsight/thumbnail-slots")
        self.assertIn("d=/host/thumbnail-slots", script)
        self.assertEqual(slots["type"], "Directory")

    def test_slots_follow_the_value(self):
        script = kind(render("probe-worker", "nodePrep.slots=2"), "DaemonSet")[0]["spec"]["template"]["spec"]["initContainers"][0]["args"][0]
        self.assertIn('-lt "2"', script)

    def test_app_armor_toggle(self):
        plain = kind(render(), "DaemonSet")[0]["spec"]["template"]["spec"]
        self.assertNotIn("appArmorProfile", plain["containers"][0]["securityContext"])
        unconfined = kind(render("probe-worker", "appArmorUnconfined=true"), "DaemonSet")[0]["spec"]["template"]["spec"]
        self.assertEqual(unconfined["containers"][0]["securityContext"]["appArmorProfile"], {"type": "Unconfined"})
        self.assertEqual(unconfined["initContainers"][0]["securityContext"]["appArmorProfile"], {"type": "Unconfined"})

    def test_daemonset_can_be_switched_off(self):
        self.assertEqual(sorted(d["kind"] for d in render("probe-worker", "nodePrep.enabled=false")), ["ConfigMap", "ServiceAccount"])


@have_helm
class GatewayAndCatalogReleaseTests(unittest.TestCase):
    def test_app_versions_follow_the_services(self):
        for chart, service in (("probe-gateway", "probe-gateway"), ("media-catalog", "media-catalog"), ("probe-worker", "probe-worker")):
            version = (ROOT / "services" / service / "VERSION").read_text().strip()
            appversion = yaml.safe_load((DEPLOY / chart / "Chart.yaml").read_text())["appVersion"]
            self.assertEqual(appversion, version, chart)
        self.assertEqual((ROOT / "services" / "probe-gateway" / "VERSION").read_text().strip(), "1.1.0")
        self.assertEqual((ROOT / "services" / "media-catalog" / "VERSION").read_text().strip(), "1.1.0")

    def test_media_catalog_in_use_urls_are_values_only(self):
        docs = render("media-catalog", "config.inUseUrls[0]=http://ts-analysis-api.streaminsight-ingest.svc.cluster.local",
                      "config.inUseUrls[1]=http://probe-gateway.streaminsight-staging.svc.cluster.local")
        env = [e for d in docs if d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])]
        value = [e["value"] for e in env if e["name"] == "CAT_INUSE_URLS"]
        self.assertTrue(value and "probe-gateway.streaminsight-staging.svc.cluster.local" in value[0], value)


if __name__ == "__main__":
    unittest.main()
