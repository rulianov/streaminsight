"""Helm lint/template tests for deploy/notification-service (no cluster). Needs `helm` and PyYAML; skipped otherwise.
    python -m unittest discover -s tests/cycle10 -p "test_helm.py"
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:                      # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "notification-service"
SCRATCH = ROOT / "tests" / "cycle10" / "scratch-values.yaml"
HELM = shutil.which("helm")
IMG = ["--set", "image.repository=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/notification-service", "--set", "image.tag=1.0.1-abc1234"]
needs_helm = unittest.skipUnless(HELM and yaml, "helm and PyYAML are needed")


def template(*args: str, name: str = "notification-service", ns: str = "streaminsight-staging", values: Path | None = None) -> list[dict]:
    argv = [HELM, "template", name, str(CHART), "-n", ns, *IMG, *(["-f", str(values)] if values else []), *args]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def kinds(docs: list[dict]) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


def fails(*args: str, **kw) -> str:
    try:
        template(*args, **kw)
    except AssertionError as exc:
        return str(exc)
    raise AssertionError("expected helm to fail")


@needs_helm
class MainRelease(unittest.TestCase):
    def setUp(self):
        self.k = kinds(template())

    def test_lint(self):
        out = subprocess.run([HELM, "lint", str(CHART), *IMG], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_objects(self):
        self.assertEqual(set(self.k), {"Deployment/notification-service", "Service/notification-service", "PodDisruptionBudget/notification-service",
                                       "ServiceAccount/notification-service", "Role/notification-service", "RoleBinding/notification-service",
                                       "Role/notification-service-livesources", "RoleBinding/notification-service-livesources", "Secret/si-notify-webhooks",
                                       "Job/notification-service-migrate", "NetworkPolicy/notification-service"})

    def test_deployment_shape(self):
        d = self.k["Deployment/notification-service"]
        spec = d["spec"]
        self.assertEqual(spec["replicas"], 2)
        self.assertEqual(spec["strategy"]["rollingUpdate"], {"maxUnavailable": 0, "maxSurge": 1})
        pod = spec["template"]["spec"]
        c = pod["containers"][0]
        self.assertEqual(c["args"], ["run"])
        self.assertTrue(pod["automountServiceAccountToken"])
        sc = c["securityContext"]
        self.assertTrue(sc["readOnlyRootFilesystem"] and sc["runAsNonRoot"] and not sc["allowPrivilegeEscalation"])
        self.assertEqual(sc["capabilities"], {"drop": ["ALL"]})
        self.assertEqual(pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertEqual(c["readinessProbe"]["httpGet"]["path"], "/readyz")
        self.assertEqual(c["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(c["resources"]["requests"], {"cpu": "50m", "memory": "128Mi"})
        self.assertEqual(c["resources"]["limits"], {"cpu": "500m", "memory": "384Mi"})
        self.assertEqual(pod["terminationGracePeriodSeconds"], 30)
        self.assertEqual(self.k["PodDisruptionBudget/notification-service"]["spec"]["minAvailable"], 1)

    def test_env_defaults_and_no_secret_values(self):
        env = {e["name"]: e for e in self.k["Deployment/notification-service"]["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["NT_DB_SCHEMA"]["value"], "notify")
        self.assertEqual((env["NT_DB_POOL_MAX"]["value"], env["NT_DB_POOL_API"]["value"], env["NT_DB_POOL_TIMEOUT_S"]["value"]), ("5", "2", "5"))
        self.assertEqual(env["NT_LEASE_NAME"]["value"], "notification-service")
        self.assertEqual(env["NT_SECRET_NAME"]["value"], "si-notify-webhooks")
        self.assertEqual(env["NT_SERVER_TIMEZONE"]["value"], "America/New_York")
        self.assertNotIn("TZ", env)
        self.assertEqual(env["NT_DEFAULT_INSTANCE"]["value"], "localhost.localdomain")
        self.assertEqual((env["NT_INDOUBT_POLICY"]["value"], env["NT_RETRY"]["value"], env["NT_MAX_ALARM_AGE_S"]["value"]), ("resend", "parity", "3600"))
        self.assertIn("secretKeyRef", env["NT_DB_URL"]["valueFrom"])
        self.assertNotIn("NT_TEST_MODE", env)
        self.assertNotIn("NT_TEST_REDIRECT", env)
        self.assertNotIn("HTTPS_PROXY", env)

    def test_rbac_is_narrow(self):
        role = self.k["Role/notification-service"]["rules"]
        secrets = [r for r in role if "secrets" in r["resources"]]
        self.assertEqual(len(secrets), 1)
        self.assertEqual(secrets[0]["resourceNames"], ["si-notify-webhooks"])
        self.assertEqual(sorted(secrets[0]["verbs"]), ["get", "patch", "update"])
        for r in role:
            self.assertNotIn("list", r["verbs"])
            self.assertNotIn("watch", r["verbs"])
            self.assertNotIn("*", r["verbs"])
        leases = [r for r in role if "leases" in r["resources"]]
        self.assertEqual({tuple(r["verbs"]) for r in leases}, {("get", "update"), ("create",)})
        self.assertEqual([r["resourceNames"] for r in leases if "resourceNames" in r], [["notification-service"]])
        ls = self.k["Role/notification-service-livesources"]
        self.assertEqual(ls["metadata"]["namespace"], "streaminsight-ingest")
        self.assertEqual(ls["rules"], [{"apiGroups": ["streaminsight.io"], "resources": ["livesources"], "verbs": ["get", "list", "watch"]}])

    def test_webhook_secret_is_created_empty_and_kept(self):
        s = self.k["Secret/si-notify-webhooks"]
        self.assertEqual(s["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        self.assertEqual(s.get("data"), {})
        self.assertNotIn("stringData", s)

    def test_migrate_hook(self):
        j = self.k["Job/notification-service-migrate"]
        self.assertEqual(j["metadata"]["annotations"]["helm.sh/hook"], "pre-install,pre-upgrade")
        self.assertEqual(j["spec"]["template"]["spec"]["containers"][0]["args"], ["migrate"])
        self.assertFalse(j["spec"]["template"]["spec"]["automountServiceAccountToken"])
        self.assertNotIn("Job/notification-service-migrate", kinds(template("--set", "database.migrate=false")))

    def test_network_policy_blocks_pod_and_service_cidrs(self):
        np = self.k["NetworkPolicy/notification-service"]["spec"]
        self.assertEqual(np["policyTypes"], ["Egress"])
        wide = [r for r in np["egress"] if any("ipBlock" in t and t["ipBlock"]["cidr"] == "0.0.0.0/0" for t in r["to"])]
        # cycle 17 (chart 0.2.0) adds a second wide rule for mail (25, 465, 587); the webhook rule is the one on 443 and 80, unchanged
        internet = [r for r in wide if {p["port"] for p in r["ports"]} == {443, 80}]
        self.assertEqual((len(internet), len(wide)), (1, 2))
        self.assertEqual(internet[0]["to"][0]["ipBlock"]["except"], ["10.42.0.0/16", "10.43.0.0/16"])
        ports = {p["port"] for r in np["egress"] for p in r["ports"]}
        self.assertTrue({53, 4222, 5432, 6443} <= ports)

    def test_route_is_off_by_default_and_exact_when_on(self):
        self.assertNotIn("HTTPRoute/notification-service", self.k)
        r = kinds(template("--set", "route.enabled=true"))["HTTPRoute/notification-service"]
        paths = [m["path"]["value"] for rule in r["spec"]["rules"] for m in rule["matches"]]
        self.assertEqual(paths, ["/api/notifications", "/v1/notifications", "/api/mutes", "/api/webhooks", "/api/incident-messages"])
        self.assertEqual(r["spec"]["rules"][0]["backendRefs"][0]["name"], "notification-service")

    def test_required_values_and_option_toggles(self):
        out = subprocess.run([HELM, "template", "x", str(CHART)], capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("image.repository is required", out.stderr)
        k = kinds(template("--set", "networkPolicy.enabled=false", "--set", "secrets.create=false", "--set", "podDisruptionBudget.enabled=false"))
        self.assertNotIn("NetworkPolicy/notification-service", k)
        self.assertNotIn("Secret/si-notify-webhooks", k)
        self.assertNotIn("PodDisruptionBudget/notification-service", k)

    def test_config_values_reach_the_pod(self):
        docs = kinds(template("--set", "config.serverTimezone=Europe/Paris", "--set", "config.indoubtPolicy=drop", "--set", "config.retry=extended",
                              "--set", "config.httpsProxy=http://proxy:3128", "--set", "config.defaultInstance=other"))
        env = {e["name"]: e.get("value") for e in docs["Deployment/notification-service"]["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual((env["NT_SERVER_TIMEZONE"], env["NT_INDOUBT_POLICY"], env["NT_RETRY"], env["HTTPS_PROXY"], env["NT_DEFAULT_INSTANCE"]),
                         ("Europe/Paris", "drop", "extended", "http://proxy:3128", "other"))

    def test_import_job_only_when_enabled(self):
        self.assertNotIn("Job/notification-service-import", self.k)
        self.assertIn("import.enabled", fails("--set", "import.enabled=true") or "import.enabled")
        j = kinds(template("--set", "import.enabled=true", "--set", "import.fileSecret=legacy-notifications-json"))["Job/notification-service-import"]
        c = j["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(c["args"], ["import", "/import/notifications.json"])
        self.assertTrue(c["volumeMounts"][0]["readOnly"])


@needs_helm
class Guards(unittest.TestCase):
    def test_test_mode_is_refused_in_the_main_release(self):
        self.assertIn("only allowed in a scratch release", fails("--set", "testMode.enabled=true", "--set", "testMode.redirect=http://mock:8080"))
        self.assertIn("needs testMode.enabled", fails("--set", "testMode.redirect=http://mock:8080"))

    def test_scratch_cannot_share_schema_secret_or_internet(self):
        base = ["--set", "scratch=true", "--set", "testMode.enabled=true", "--set", "testMode.redirect=http://mock:8080", "--set", "networkPolicy.allowInternet=false"]
        self.assertIn("own database.schema", fails(*base, "--set", "secrets.webhooksName=other"))
        self.assertIn("own secrets.webhooksName", fails(*base, "--set", "database.schema=other"))
        self.assertIn("allowInternet=false", fails("--set", "scratch=true", "--set", "database.schema=o", "--set", "secrets.webhooksName=o"))
        self.assertIn("needs testMode.redirect", fails("--set", "scratch=true", "--set", "testMode.enabled=true", "--set", "database.schema=o", "--set", "secrets.webhooksName=o",
                                                       "--set", "networkPolicy.allowInternet=false"))


@needs_helm
class ScratchRelease(unittest.TestCase):
    def test_scratch_values_render_a_safe_release(self):
        k = kinds(template(name="notification-service-c10", ns="si-c10-scratch", values=SCRATCH))
        d = k["Deployment/notification-service-c10"]
        env = {e["name"]: e.get("value") for e in d["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["NT_TEST_MODE"], "true")
        self.assertEqual(env["NT_TEST_REDIRECT"], "http://mock-webhook.si-c10-scratch.svc:8080")
        self.assertEqual((env["NT_DB_SCHEMA"], env["NT_LEASE_NAME"], env["NT_SECRET_NAME"]), ("c10scratch", "notification-service-c10", "si-notify-webhooks-c10"))
        self.assertEqual((env["NT_KV_SOURCE_STATE"], env["NT_KV_BRIDGE"], env["NT_INGEST_NAMESPACE"]), ("SOURCE_STATE_C10", "SI_LEGACY_BRIDGE_C10", "si-c10-scratch"))
        np = k["NetworkPolicy/notification-service-c10"]["spec"]
        self.assertFalse(any("ipBlock" in t and t["ipBlock"]["cidr"] == "0.0.0.0/0" for r in np["egress"] for t in r["to"]))
        self.assertTrue(any(t.get("podSelector", {}).get("matchLabels") == {"app": "mock-webhook"} for r in np["egress"] for t in r["to"]))
        role = k["Role/notification-service-c10"]["rules"][0]
        self.assertEqual(role["resourceNames"], ["si-notify-webhooks-c10"])
        self.assertIn("Secret/si-notify-webhooks-c10", k)
        self.assertNotIn("Secret/si-notify-webhooks", k)


BRIDGE = ROOT / "deploy" / "legacy-bridge"


def bridge(values: str, name: str) -> dict[str, dict]:
    argv = [HELM, "template", name, str(BRIDGE), "-n", "streaminsight-ingest", "--set", "image.repository=r/x", "--set", "image.tag=1.3.0-abc", "-f", str(BRIDGE / values)]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return kinds([d for d in yaml.safe_load_all(out.stdout) if d])


@needs_helm
class BridgeReleases(unittest.TestCase):
    """legacy-bridge 1.3.0: the two new releases of cycle 10 (the old three are compared with the previous chart by tests/cycle9/test_helm.py)."""

    def env(self, d):
        return {e["name"]: e.get("value") for e in d["spec"]["template"]["spec"]["containers"][0]["env"]}

    def test_events_release_reads_the_sqlite_like_the_other_bridges(self):
        k = bridge("values-events.yaml", "legacy-bridge-events")
        d = k["Deployment/legacy-bridge-events"]
        self.assertEqual(self.env(d)["BRIDGE_TABLES"], "events")
        pod = d["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["volumes"][0]["persistentVolumeClaim"], {"claimName": "legacy-core-data", "readOnly": True})
        self.assertNotIn("Role/legacy-bridge-events", k)

    def test_status_release_has_no_pvc_and_a_read_only_livesource_role(self):
        k = bridge("values-status.yaml", "legacy-bridge-status")
        d = k["Deployment/legacy-bridge-status"]
        pod = d["spec"]["template"]["spec"]
        env = self.env(d)
        self.assertEqual((env["BRIDGE_TABLES"], env["BRIDGE_STATUS_URL"], env["BRIDGE_STATE_BUCKET"], env["BRIDGE_CR_NAMESPACE"]),
                         ("status", "http://legacy-core.streaminsight-ingest.svc:80/api/status", "SOURCE_STATE", "streaminsight-ingest"))
        self.assertEqual([v["name"] for v in pod["volumes"]], ["tmp"])
        self.assertEqual([m["name"] for m in pod["containers"][0]["volumeMounts"]], ["tmp"])
        self.assertTrue(pod["automountServiceAccountToken"])
        self.assertEqual(pod["serviceAccountName"], "legacy-bridge-status")
        rules = k["Role/legacy-bridge-status"]["rules"]
        self.assertEqual(rules, [{"apiGroups": ["streaminsight.io"], "resources": ["livesources"], "verbs": ["get", "list"]}])

    def test_the_default_release_has_no_rbac_and_no_status_env(self):
        out = subprocess.run([HELM, "template", "legacy-bridge", str(BRIDGE), "-n", "streaminsight-ingest", "--set", "image.repository=r/x", "--set", "image.tag=1.3.0-abc"],
                             capture_output=True, text=True)
        k = kinds([d for d in yaml.safe_load_all(out.stdout) if d])
        self.assertEqual(set(k), {"Service/legacy-bridge", "Deployment/legacy-bridge"})
        self.assertNotIn("BRIDGE_STATUS_URL", self.env(k["Deployment/legacy-bridge"]))


class GateScripts(unittest.TestCase):
    def test_every_script_has_valid_bash_syntax_and_no_real_address(self):
        for f in sorted((ROOT / "tests" / "cycle10").glob("*.sh")) + [ROOT / "deploy" / "notification-service" / "db-init.sh"]:
            with self.subTest(f.name):
                self.assertEqual(subprocess.run(["bash", "-n", str(f)]).returncode, 0)
                if f.name != "common.sh":
                    self.assertNotIn("192.0.2.159", f.read_text())       # only common.sh names the production address, to REFUSE it

    def test_values_files_carry_no_webhook_or_token(self):
        import re
        for f in (CHART / "values.yaml", SCRATCH):
            text = f.read_text()
            self.assertIsNone(re.search(r"hooks\.slack\.com/services|logic\.azure\.com|\d{6,}:[A-Za-z0-9_-]{30,}", text), f.name)


if __name__ == "__main__":
    unittest.main()
