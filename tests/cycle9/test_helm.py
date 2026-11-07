"""Helm lint/template tests for the cycle 9 charts (no cluster): deploy/metrics-service and deploy/legacy-bridge 0.3.0 (the alarm and scte35 releases must render
exactly as before apart from version labels and the image; the third release legacy-bridge-metrics).

Needs `helm` and PyYAML; skipped otherwise. The previous bridge chart (0.2.1, app 1.1.1) comes from git (BASE).
    python -m unittest discover -s tests/cycle9 -p "test_helm.py"
"""
from __future__ import annotations

import difflib
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

try:
    import yaml
except ImportError:                      # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
BASE = "103da0f"                         # last commit before cycle 9: bridge chart 0.2.1 (app 1.1.1)
HELM = shutil.which("helm")
IMG = ["--set", "image.repository=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/x", "--set", "image.tag=1.0.0-abc1234"]
needs_helm = unittest.skipUnless(HELM and yaml, "helm and PyYAML are needed")


def helm(*args: str, chart: Path | str, name: str = "rel", namespace: str = "ns", cmd: str = "template") -> str:
    argv = [HELM, cmd, *([name] if cmd == "template" else []), str(chart), *(["-n", namespace] if cmd == "template" else []), *args]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return out.stdout


def docs(text: str) -> list[dict]:
    return [d for d in yaml.safe_load_all(text) if d]


def kinds(ds: list[dict]) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in ds}


def git_chart(path: str, dest: Path) -> Path:
    data = subprocess.run(["git", "-C", str(ROOT), "archive", BASE, path], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=BytesIO(data)) as tar:
        tar.extractall(dest)
    return dest / path


def container(deploy: dict) -> dict:
    return deploy["spec"]["template"]["spec"]["containers"][0]


def env(c: dict) -> dict:
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in c["env"]}


@needs_helm
class MetricsServiceChart(unittest.TestCase):
    chart = ROOT / "deploy" / "metrics-service"

    def test_lint(self):
        helm(*IMG, chart=self.chart, cmd="lint")

    def test_default_objects(self):
        k = kinds(docs(helm(*IMG, chart=self.chart, name="metrics-service")))
        self.assertEqual(sorted(k), sorted([
            "CronJob/metrics-service-partitions", "CronJob/metrics-service-rollup", "Deployment/metrics-service-api", "Deployment/metrics-service-writer",
            "HorizontalPodAutoscaler/metrics-service-api", "Job/metrics-service-migrate", "PodDisruptionBudget/metrics-service-api", "Service/metrics-service-api"]))
        self.assertFalse([n for n in k if n.startswith("HTTPRoute")])                 # route.enabled defaults to false

    def test_writer_is_a_single_unscaled_consumer(self):
        k = kinds(docs(helm(*IMG, chart=self.chart, name="metrics-service")))
        w = k["Deployment/metrics-service-writer"]
        self.assertEqual(w["spec"]["replicas"], 1)
        self.assertEqual(w["spec"]["strategy"]["rollingUpdate"], {"maxUnavailable": 0, "maxSurge": 1})
        self.assertEqual(k["HorizontalPodAutoscaler/metrics-service-api"]["spec"]["scaleTargetRef"]["name"], "metrics-service-api")
        self.assertNotIn("ScaledObject", {d["kind"] for d in k.values()})
        self.assertEqual(container(w)["args"], ["writer"])
        self.assertEqual(env(container(w))["MS_STREAM"], "TELEMETRY")

    def test_security_context_and_api_probes(self):
        k = kinds(docs(helm(*IMG, chart=self.chart, name="metrics-service")))
        for name in ("Deployment/metrics-service-api", "Deployment/metrics-service-writer", "CronJob/metrics-service-rollup", "CronJob/metrics-service-partitions"):
            d = k[name]
            spec = d["spec"]["template"]["spec"] if d["kind"] == "Deployment" else d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            sc = spec["containers"][0]["securityContext"]
            self.assertEqual((sc["runAsUser"], sc["readOnlyRootFilesystem"], sc["capabilities"]), (10001, True, {"drop": ["ALL"]}), name)
            self.assertEqual(spec["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
            self.assertFalse(spec["automountServiceAccountToken"])
            self.assertNotIn("persistentVolumeClaim", str(spec["volumes"]))
        api = container(k["Deployment/metrics-service-api"])
        self.assertEqual(api["readinessProbe"]["httpGet"]["path"], "/healthz")                  # fallback on: stays an endpoint while the DB is down
        k2 = kinds(docs(helm(*IMG, "--set", "config.legacyFallback=false", chart=self.chart, name="metrics-service")))
        self.assertEqual(container(k2["Deployment/metrics-service-api"])["readinessProbe"]["httpGet"]["path"], "/readyz")

    def test_cronjobs(self):
        k = kinds(docs(helm(*IMG, chart=self.chart, name="metrics-service")))
        r, p = k["CronJob/metrics-service-rollup"], k["CronJob/metrics-service-partitions"]
        self.assertEqual((r["spec"]["schedule"], r["spec"]["concurrencyPolicy"], r["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"]), ("*/5 * * * *", "Forbid", 240))
        self.assertEqual((p["spec"]["schedule"], p["spec"]["concurrencyPolicy"], p["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"]), ("*/15 * * * *", "Forbid", 300))
        c = r["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(c["args"], ["rollup"])
        self.assertEqual(env(c)["MS_ROLLUP_BUDGET_S"], "200")

    def test_retention_values_reach_every_role(self):
        ds = docs(helm(*IMG, "--set", "config.rawRetentionHours=6", chart=self.chart, name="metrics-service"))
        for d in ds:
            if d["kind"] in ("Deployment", "Job"):
                self.assertEqual(env(container(d))["MS_RAW_RETENTION_HOURS"], "6", d["metadata"]["name"])
            if d["kind"] == "CronJob":
                self.assertEqual(env(d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0])["MS_RAW_RETENTION_HOURS"], "6")

    def test_route_claims_only_api_metrics_and_v1_metrics(self):
        k = kinds(docs(helm(*IMG, "--set", "route.enabled=true", chart=self.chart, name="metrics-service")))
        rule = k["HTTPRoute/metrics-service"]["spec"]["rules"][0]
        self.assertEqual([m["path"] for m in rule["matches"]], [{"type": "Exact", "value": "/api/metrics"}, {"type": "PathPrefix", "value": "/v1/metrics"}])
        self.assertEqual(rule["backendRefs"][0]["name"], "metrics-service-api")

    def test_migrate_hook(self):
        k = kinds(docs(helm(*IMG, chart=self.chart, name="metrics-service")))
        j = k["Job/metrics-service-migrate"]
        self.assertEqual(j["metadata"]["annotations"]["helm.sh/hook"], "pre-install,pre-upgrade")
        self.assertEqual(j["spec"]["template"]["spec"]["containers"][0]["args"], ["migrate"])

    def test_scratch_schema_override(self):
        ds = docs(helm(*IMG, "--set", "database.schema=msscratch", chart=self.chart, name="metrics-service"))
        self.assertEqual(env(container(kinds(ds)["Deployment/metrics-service-writer"]))["MS_DB_SCHEMA"], "msscratch")


@needs_helm
class BridgeChart(unittest.TestCase):
    chart = ROOT / "deploy" / "legacy-bridge"

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="c9-helm-"))
        cls.old = git_chart("deploy/legacy-bridge", cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def render(self, chart, tag, extra=(), name="legacy-bridge"):
        return helm("--set", "image.repository=r/x", "--set", f"image.tag={tag}", *extra, chart=chart, name=name, namespace="streaminsight-ingest")

    def diff(self, old: str, new: str) -> list[str]:
        return [l[1:].strip() for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0) if l[:1] in "+-" and l[:3] not in ("+++", "---")]

    def test_alarm_release_renders_as_before_apart_from_versions(self):
        d = self.diff(self.render(self.old, "1.1.1-abc"), self.render(self.chart, "1.2.0-abc"))
        self.assertEqual(sorted(d), sorted(['app.kubernetes.io/version: "1.1.1"'] * 3 + ['app.kubernetes.io/version: "1.2.0"'] * 3 +
                                           ['image: "r/x:1.1.1-abc"', 'image: "r/x:1.2.0-abc"', '- { name: BRIDGE_VERSION, value: "1.1.1" }',
                                            '- { name: BRIDGE_VERSION, value: "1.2.0" }']))

    def test_scte35_release_renders_as_before_apart_from_versions(self):
        extra = ["--set", "nameOverride=legacy-bridge-scte35", "--set", "config.tables=scte35", "--set", "config.resyncSubject=si.v1.legacy.bridge.resync.scte35"]
        d = self.diff(self.render(self.old, "1.1.1-abc", extra, "legacy-bridge-scte35"), self.render(self.chart, "1.2.0-abc", extra, "legacy-bridge-scte35"))
        self.assertTrue(all("1.1.1" in l or "1.2.0" in l for l in d), d)
        self.assertEqual(len(d), 10)

    def test_third_release_for_the_metrics_tables(self):
        ds = docs(self.render(self.chart, "1.2.0-abc", ["--set", "nameOverride=legacy-bridge-metrics", "--set", "config.tables=metrics\\,pid_metrics\\,srt_metrics",
                                                          "--set", "config.resyncSubject=si.v1.legacy.bridge.resync.metrics"], "legacy-bridge-metrics"))
        k = kinds(ds)
        d = k["Deployment/legacy-bridge-metrics"]
        e = env(container(d))
        self.assertEqual((e["BRIDGE_TABLES"], e["BRIDGE_RESYNC_SUBJECT"], e["BRIDGE_START"]), ("metrics,pid_metrics,srt_metrics", "si.v1.legacy.bridge.resync.metrics", "latest"))
        self.assertEqual(d["spec"]["strategy"]["type"], "Recreate")
        vols = {v["name"]: v for v in d["spec"]["template"]["spec"]["volumes"]}
        self.assertTrue(vols["legacy-data"]["persistentVolumeClaim"]["readOnly"])
        self.assertNotIn("BRIDGE_TS_STREAM_LIMIT", e)
        e2 = env(container(kinds(docs(self.render(self.chart, "1.2.0-abc", ["--set", "config.tsStreamLimit=500"])))["Deployment/legacy-bridge"]))
        self.assertEqual(e2["BRIDGE_TS_STREAM_LIMIT"], "500")


if __name__ == "__main__":
    unittest.main()
