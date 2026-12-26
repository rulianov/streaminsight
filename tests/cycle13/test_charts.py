"""Cycle 13 chart checks that need no cluster: `helm lint`, `helm template`, the RBAC / security invariants of docs/design/cycle13-source-controller.md section 7,
and that the rendered config.json is accepted by the operator's own Config parser (a typo in values.yaml would otherwise stop the operator at start).

    python -m unittest tests.cycle13.test_charts        (from the repository root; needs helm, PyYAML and the source-controller package on PYTHONPATH)
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "source-controller" / "src"))
CHART = ROOT / "deploy" / "source-controller"
BASE = ["--set", "image.repository=123.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-controller", "--set", "image.tag=1.0.0-abc1234",
        "--set", "probeImage=123.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker:1.1.0-abc1234"]
have_helm = unittest.skipUnless(shutil.which("helm"), "helm is not installed")


def render(*sets: str, namespace: str = "streaminsight-staging", only: str | None = None) -> list[dict]:
    args = ["helm", "template", "rel", str(CHART), "-n", namespace, *BASE]
    for item in sets:
        args += ["--set", item]
    if only:
        args += ["-s", only]
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def kind(docs: list[dict], name: str) -> list[dict]:
    return [d for d in docs if d["kind"] == name]


@have_helm
class ChartTests(unittest.TestCase):
    def test_lint_and_required_values(self):
        out = subprocess.run(["helm", "lint", str(CHART), *BASE], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        out = subprocess.run(["helm", "template", "x", str(CHART)], capture_output=True, text=True)
        self.assertIn("image.repository is required", out.stderr)
        out = subprocess.run(["helm", "template", "x", str(CHART), *BASE[:4]], capture_output=True, text=True)
        self.assertIn("probeImage is required", out.stderr)

    def test_no_secret_access_anywhere(self):
        docs = render()
        for role in kind(docs, "Role") + kind(docs, "ClusterRole"):
            for rule in role["rules"]:
                if "secrets" in rule.get("resources", []):      # 2.3.0: the passphrase Secret of an input test, create only
                    self.assertEqual((role["kind"], rule["resources"], rule["verbs"]), ("Role", ["secrets"], ["create"]))
                self.assertNotIn("*", rule.get("resources", []))
                self.assertNotIn("*", rule.get("verbs", []))

    def test_roles_match_the_design(self):
        docs = render()
        roles = {(r["metadata"]["name"], r["metadata"].get("namespace")): r for r in kind(docs, "Role")}
        ingest = roles[("source-controller", "streaminsight-ingest")]["rules"]
        by = {(tuple(r["apiGroups"]), tuple(r["resources"])): set(r["verbs"]) for r in ingest}
        self.assertEqual(by[(("streaminsight.io",), ("livesources",))], {"get", "list", "watch"})            # never writes spec or annotations
        self.assertEqual(by[(("streaminsight.io",), ("livesources/status",))], {"get", "patch", "update"})
        self.assertEqual(by[(("",), ("pods",))], {"get", "list", "watch", "create", "delete", "patch"})
        self.assertEqual(by[(("",), ("pods/resize",))], {"patch"})
        self.assertEqual(by[(("events.k8s.io",), ("events",))], {"create", "patch"})
        lease = roles[("source-controller-lease", None)]["rules"]
        self.assertTrue(any(r.get("resourceNames") == ["source-controller"] for r in lease))
        cluster = kind(docs, "ClusterRole")[0]["rules"]
        self.assertEqual({(tuple(r["apiGroups"]), tuple(r["resources"])) for r in cluster}, {(("",), ("nodes",)), (("metrics.k8s.io",), ("pods",))})
        for binding in kind(docs, "RoleBinding") + kind(docs, "ClusterRoleBinding"):
            self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "source-controller", "namespace": "streaminsight-staging"}])

    def test_deployment_posture(self):
        dep = kind(render(), "Deployment")[0]
        spec = dep["spec"]["template"]["spec"]
        main = spec["containers"][0]
        self.assertEqual(dep["spec"]["replicas"], 2)
        self.assertEqual((spec["securityContext"]["runAsNonRoot"], main["securityContext"]["readOnlyRootFilesystem"], main["securityContext"]["capabilities"]),
                         (True, True, {"drop": ["ALL"]}))
        self.assertNotIn("appArmorProfile", main["securityContext"])               # baseline PSA in streaminsight-staging rejects Unconfined (F-5)
        env = {e["name"]: e.get("value") for e in main["env"]}
        self.assertEqual((env["SC_NAMESPACE"], env["SC_SELF_NAMESPACE"], env["SC_CONFIG_FILE"]),
                         ("streaminsight-ingest", "streaminsight-staging", "/etc/source-controller/config.json"))
        self.assertTrue(env["SC_DEFAULT_IMAGE"].endswith("probe-worker:1.1.0-abc1234"))
        self.assertIn("checksum/config", dep["spec"]["template"]["metadata"]["annotations"])
        forced = kind(render("appArmorUnconfined=true"), "Deployment")[0]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(forced["securityContext"]["appArmorProfile"], {"type": "Unconfined"})
        cfg = json.loads(kind(render(), "ConfigMap")[0]["data"]["config.json"])
        self.assertTrue(cfg["apparmorUnconfined"])                                  # ...while the probe pods it creates keep Unconfined

    def test_the_rendered_config_is_accepted_and_has_the_decisions(self):
        from source_controller.config import Config
        cm = kind(render(), "ConfigMap")[0]
        doc = json.loads(cm["data"]["config.json"])
        cfg = Config.from_mapping(doc)
        self.assertEqual((cfg.model.version, cfg.model.cpuBaseMilli, cfg.model.cpuPerMbpsMilli, cfg.model.memoryBaseMiB, cfg.model.memoryRingFactor, cfg.model.memoryToolMiB),
                         ("c13-1", 75.0, 9.0, 75.0, 1.06, 10.0))
        self.assertEqual((cfg.max_memory_limit, cfg.sizing_shrink_limits, cfg.sizing_shrink_after_s, cfg.relocate_enabled, cfg.shadow_default),
                         (8 * 1024**3, False, 1800.0, False, True))
        self.assertEqual((cfg.rate_create, cfg.rate_create_burst, cfg.rate_resize, cfg.rate_status, cfg.rollout_max_unavailable_percent), (10.0, 20.0, 5.0, 20.0, 5.0))
        self.assertEqual(cfg, Config.from_mapping(doc).with_(pod_identity=cfg.pod_identity))
        defaults = Config()                                        # values.yaml states the design defaults explicitly: they must not drift from the code
        for field in ("sizing_grow_band", "sizing_shrink_ratio", "sizing_shrink_after_s", "sizing_shrink_quiet_after_grow_s", "sizing_min_pod_age_s",
                      "flip_back_grace_s", "replace_ready_timeout_s", "lease_duration_s", "listener_port_lo", "resize_error_retry_s"):
            self.assertEqual(getattr(cfg, field), getattr(defaults, field), field)

    def test_the_vap_is_a_separate_optional_template(self):
        self.assertEqual(kind(render(), "ValidatingAdmissionPolicy"), [])
        docs = render("vap.enabled=true", "vap.imageRepository=123.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker")
        policy, binding = kind(docs, "ValidatingAdmissionPolicy")[0], kind(docs, "ValidatingAdmissionPolicyBinding")[0]
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertIn("system:serviceaccount:streaminsight-staging:source-controller", policy["spec"]["matchConditions"][0]["expression"])
        text = " ".join(v["expression"] for v in policy["spec"]["validations"])
        for needle in ("startsWith(variables.image)", "'probe-worker'", "automountServiceAccountToken == false", "hostPID", "hostIPC", "'ALL' in", "s.secret.name.startsWith",
                       "/var/lib/streaminsight/thumbnail-slots"):
            self.assertIn(needle, text)
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        only = render("vap.enabled=true", "vap.imageRepository=x/y", only="templates/vap.yaml")
        self.assertEqual({d["kind"] for d in only}, {"ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"})
        out = subprocess.run(["helm", "template", "x", str(CHART), *BASE, "--set", "vap.enabled=true"], capture_output=True, text=True)
        self.assertIn("vap.imageRepository is required", out.stderr)

    def test_service_pdb_and_optional_service_monitor(self):
        docs = render()
        self.assertEqual(len(kind(docs, "PodDisruptionBudget")), 1)
        self.assertEqual(kind(docs, "Service")[0]["spec"]["ports"][0]["port"], 8080)
        self.assertEqual(kind(docs, "ServiceMonitor"), [])
        self.assertEqual(len(kind(render("metrics.serviceMonitor.enabled=true"), "ServiceMonitor")), 1)


if __name__ == "__main__":
    unittest.main()
