"""Helm lint/template tests for the cycle 8 charts (no cluster): deploy/scte35-service, deploy/legacy-bridge 1.1.0 (nameOverride; the alarm
release must render exactly as 1.0.0 apart from version labels), deploy/ts-analysis 1.1.0 (TA_DB_OWNERS).

Needs `helm` and PyYAML; skipped otherwise. The 1.0.0 bridge chart and the 1.0.1 ts-analysis chart come from git (BASE below).
    python -m unittest discover -s tests/cycle8 -p "test_helm.py"
"""
from __future__ import annotations

import difflib
import json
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
BASE = "bb3b1c5"                          # cycle 8 design merge: bridge chart 0.1.0 (app 1.0.0), ts-analysis chart 0.1.0 (app 1.0.1)
HELM = shutil.which("helm")
IMG = ["--set", "image.repository=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/x", "--set", "image.tag=1.0.0-abc1234"]
needs_helm = unittest.skipUnless(HELM and yaml, "helm and PyYAML are needed")


def helm(*args: str, chart: Path | str, name: str = "rel", namespace: str = "ns", cmd: str = "template") -> str:
    out = subprocess.run([HELM, cmd, *( [name] if cmd == "template" else [] ), str(chart), *(["-n", namespace] if cmd == "template" else []), *args],
                         capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return out.stdout


def docs(text: str) -> list[dict]:
    return [d for d in yaml.safe_load_all(text) if d]


def git_chart(path: str, dest: Path) -> Path:
    data = subprocess.run(["git", "-C", str(ROOT), "archive", BASE, path], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=BytesIO(data)) as tar:
        tar.extractall(dest)
    return dest / path


def kinds(ds: list[dict]) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in ds}


def container(deploy: dict) -> dict:
    return deploy["spec"]["template"]["spec"]["containers"][0]


def env(c: dict) -> dict:
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in c["env"]}


@needs_helm
class Scte35Chart(unittest.TestCase):
    chart = ROOT / "deploy" / "scte35-service"

    def render(self, *args: str) -> dict[str, dict]:
        return kinds(docs(helm(*IMG, *args, chart=self.chart, name="scte35-service", namespace="streaminsight-staging")))

    def test_lint(self):
        out = helm(*IMG, "--set", "route.enabled=true", chart=self.chart, cmd="lint")
        self.assertIn("0 chart(s) failed", out)

    def test_default_objects(self):
        objs = self.render()
        self.assertEqual(sorted(objs), ["Deployment/scte35-service-api", "Deployment/scte35-service-ingest",
                                        "HorizontalPodAutoscaler/scte35-service-api", "Job/scte35-service-migrate",
                                        "PodDisruptionBudget/scte35-service-api", "Service/scte35-service-api"])

    def test_route_is_off_by_default_and_exact_when_on(self):
        self.assertNotIn("HTTPRoute/scte35-service", self.render())
        route = self.render("--set", "route.enabled=true")["HTTPRoute/scte35-service"]
        [rule] = route["spec"]["rules"]
        self.assertEqual([(m["path"]["type"], m["path"]["value"]) for m in rule["matches"]],
                         [("Exact", "/api/scte35"), ("PathPrefix", "/api/scte35"), ("PathPrefix", "/v1/scte35")])
        self.assertTrue(all("method" not in m for m in rule["matches"]))
        self.assertEqual(rule["backendRefs"], [{"name": "scte35-service-api", "port": 80}])
        self.assertEqual(route["spec"]["parentRefs"], [{"name": "streaminsight", "namespace": "streaminsight-staging"}])
        for forbidden in ("/", "/api", "/v1", "/api/analyses", "/api/analysis", "/api/database", "/api/alarms", "/api/capture", "/api/streams"):
            self.assertNotIn(forbidden, [m["path"]["value"] for m in rule["matches"]])

    def test_api_deployment(self):
        d = self.render()["Deployment/scte35-service-api"]
        self.assertNotIn("replicas", d["spec"])                                    # the HPA owns the replicas
        self.assertEqual(d["spec"]["strategy"]["rollingUpdate"], {"maxUnavailable": 0, "maxSurge": 1})
        c = container(d)
        self.assertEqual(c["args"], ["api"])
        self.assertEqual(c["resources"], {"requests": {"cpu": "200m", "memory": "256Mi"}, "limits": {"memory": "768Mi"}})
        self.assertEqual(c["lifecycle"]["preStop"]["exec"]["command"], ["sleep", "5"])
        self.assertEqual(d["spec"]["template"]["spec"]["terminationGracePeriodSeconds"], 30)
        e = env(c)
        self.assertEqual(e["SC_DB_URL"], {"secretKeyRef": {"name": "scte35-service-db", "key": "uri"}})
        self.assertEqual((e["SC_ID_BASE"], e["SC_SUBJECT_FILTER"], e["SC_RESYNC_SUBJECT"], e["SC_LEGACY_FALLBACK"], e["SC_RETENTION_DAYS"]),
                         ("1000000000", "si.v1.scte35.>", "si.v1.legacy.bridge.resync.scte35", "true", "30"))
        self.assertEqual(c["readinessProbe"]["httpGet"]["path"], "/healthz")        # legacyFallback true: pod stays an endpoint (F2)
        ctx = d["spec"]["template"]["spec"]["securityContext"]
        self.assertEqual((ctx["runAsNonRoot"], ctx["runAsUser"]), (True, 10001))
        self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
        self.assertNotIn("appArmorProfile", c["securityContext"])

    def test_ingest_deployment_is_a_singleton_without_autoscaling(self):
        objs = self.render()
        d = objs["Deployment/scte35-service-ingest"]
        self.assertEqual(d["spec"]["replicas"], 1)
        c = container(d)
        self.assertEqual(c["args"], ["ingest"])
        e = env(c)
        self.assertEqual((e["SC_ANTI_ENTROPY_S"], e["SC_ANTI_ENTROPY_MAX_LAG"], e["SC_INGEST_START"]), ("60", "100", "first"))
        self.assertEqual(c["resources"]["requests"], {"cpu": "50m", "memory": "128Mi"})
        self.assertEqual({o["spec"]["scaleTargetRef"]["name"] for k, o in objs.items() if k.startswith("HorizontalPodAutoscaler")}, {"scte35-service-api"})

    def test_hpa_and_pdb(self):
        objs = self.render()
        hpa = objs["HorizontalPodAutoscaler/scte35-service-api"]["spec"]
        self.assertEqual((hpa["minReplicas"], hpa["maxReplicas"]), (2, 6))
        self.assertEqual(hpa["metrics"][0]["resource"]["target"], {"type": "Utilization", "averageUtilization": 70})
        self.assertEqual(objs["PodDisruptionBudget/scte35-service-api"]["spec"]["minAvailable"], 1)
        off = self.render("--set", "autoscaling.enabled=false", "--set", "api.podDisruptionBudget.enabled=false")
        self.assertNotIn("HorizontalPodAutoscaler/scte35-service-api", off)
        self.assertNotIn("PodDisruptionBudget/scte35-service-api", off)
        self.assertEqual(off["Deployment/scte35-service-api"]["spec"]["replicas"], 2)

    def test_migrate_hook(self):
        job = self.render()["Job/scte35-service-migrate"]
        ann = job["metadata"]["annotations"]
        self.assertEqual((ann["helm.sh/hook"], ann["helm.sh/hook-delete-policy"]), ("pre-install,pre-upgrade", "before-hook-creation,hook-succeeded"))
        self.assertEqual(container(job)["args"], ["migrate"])
        self.assertNotIn("Job/scte35-service-migrate", self.render("--set", "database.migrate=false"))

    def test_toggles(self):
        objs = self.render("--set", "api.appArmorUnconfined=true", "--set", "ingest.appArmorUnconfined=true", "--set", "config.legacyFallback=false",
                           "--set", "config.ingestStart=new", "--set", "config.idBase=2000000000", "--set", "config.legacyUrl=")
        self.assertEqual(container(objs["Deployment/scte35-service-api"])["securityContext"]["appArmorProfile"], {"type": "Unconfined"})
        self.assertEqual(container(objs["Deployment/scte35-service-ingest"])["securityContext"]["appArmorProfile"], {"type": "Unconfined"})
        e = env(container(objs["Deployment/scte35-service-api"]))
        self.assertEqual((e["SC_LEGACY_FALLBACK"], e["SC_INGEST_START"], e["SC_ID_BASE"], e["SC_LEGACY_URL"]), ("false", "new", "2000000000", ""))
        self.assertEqual(container(objs["Deployment/scte35-service-api"])["readinessProbe"]["httpGet"]["path"], "/readyz")

    def test_readiness_follows_the_fallback(self):
        """F2: the DB ping is a readiness condition only when the pod cannot answer without the database."""
        def path(*sets):
            objs = self.render(*sets)
            return container(objs["Deployment/scte35-service-api"])["readinessProbe"]["httpGet"]["path"]
        self.assertEqual(path(), "/healthz")
        self.assertEqual(path("--set", "config.legacyFallback=false"), "/readyz")
        self.assertEqual(path("--set", "config.legacyUrl="), "/readyz")                  # fallback impossible without a URL
        objs = self.render()
        self.assertEqual(container(objs["Deployment/scte35-service-ingest"])["readinessProbe"]["httpGet"]["path"], "/readyz")

    def test_image_is_required(self):
        with self.assertRaises(AssertionError):
            helm(chart=self.chart)
        with self.assertRaises(AssertionError):
            helm("--set", "image.repository=r/x", chart=self.chart)

    def test_every_object_carries_the_labels_and_the_selectors_match(self):
        objs = self.render("--set", "route.enabled=true")
        for key, o in objs.items():
            self.assertEqual(o["metadata"]["labels"]["app.kubernetes.io/name"], "scte35-service", key)
        for name, comp in (("scte35-service-api", "api"), ("scte35-service-ingest", "ingest")):
            sel = objs[f"Deployment/{name}"]["spec"]["selector"]["matchLabels"]
            labels = objs[f"Deployment/{name}"]["spec"]["template"]["metadata"]["labels"]
            self.assertEqual(sel["app.kubernetes.io/component"], comp)
            self.assertTrue(set(sel.items()) <= set(labels.items()))
        svc = objs["Service/scte35-service-api"]["spec"]
        self.assertEqual(svc["selector"], objs["Deployment/scte35-service-api"]["spec"]["selector"]["matchLabels"])

    def test_db_init_script(self):
        script = ROOT / "deploy" / "scte35-service" / "db-init.sh"
        self.assertTrue(script.stat().st_mode & 0o111, "db-init.sh must be executable")
        out = subprocess.run(["bash", str(script)], capture_output=True, text=True, env={"DRY_RUN": "1", "PATH": "/usr/bin:/bin"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("scte35-db-credentials", out.stdout)
        self.assertIn("scte35-service-db", out.stdout)
        self.assertTrue((ROOT / "services" / "scte35-service" / "prepare-context.sh").stat().st_mode & 0o111)


@needs_helm
class BridgeChart(unittest.TestCase):
    chart = ROOT / "deploy" / "legacy-bridge"

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="c8-helm-"))
        cls.old = git_chart("deploy/legacy-bridge", cls.tmp)

    def render(self, chart: Path, *args: str, name: str = "legacy-bridge") -> str:
        return helm(*IMG, *args, chart=chart, name=name, namespace="streaminsight-ingest")

    def test_lint(self):
        self.assertIn("0 chart(s) failed", helm(*IMG, chart=self.chart, cmd="lint"))

    def test_alarm_release_renders_exactly_as_before_apart_from_the_version(self):
        old = self.render(self.old).splitlines()
        new = self.render(self.chart).splitlines()
        changed = [l for l in difflib.unified_diff(old, new, lineterm="", n=0) if l[:1] in "+-" and l[:3] not in ("+++", "---")]
        self.assertTrue(changed, "the app version moved to 1.1.1")
        self.assertEqual({l[1:].strip().replace("1.1.1", "X").replace("1.0.0", "X") for l in changed if l[0] == "-"} |
                         {l[1:].strip().replace("1.1.1", "X").replace("1.0.0", "X") for l in changed if l[0] == "+"},
                         {'app.kubernetes.io/version: "X"', '- { name: BRIDGE_VERSION, value: "X" }'})
        self.assertEqual(len(changed) % 2, 0)

    def test_alarm_release_with_values_matches_too(self):
        args = ("--set", "config.pollSeconds=1", "--set", "appArmorUnconfined=true", "--set", "podAnnotations.rollout=1")
        old, new = self.render(self.old, *args), self.render(self.chart, *args)
        norm = lambda t: t.replace('"1.1.1"', '"X"').replace('"1.0.0"', '"X"')
        self.assertEqual(norm(new), norm(old))

    def test_second_release_renders_distinct_objects(self):
        args = ("--set", "nameOverride=legacy-bridge-scte35", "--set", "config.tables=scte35",
                "--set", "config.resyncSubject=si.v1.legacy.bridge.resync.scte35")
        alarm = kinds(docs(self.render(self.chart)))
        scte = kinds(docs(self.render(self.chart, *args, name="legacy-bridge-scte35")))
        self.assertEqual(sorted(alarm), ["Deployment/legacy-bridge", "Service/legacy-bridge"])
        self.assertEqual(sorted(scte), ["Deployment/legacy-bridge-scte35", "Service/legacy-bridge-scte35"])
        d = scte["Deployment/legacy-bridge-scte35"]
        self.assertEqual(d["spec"]["selector"]["matchLabels"], {"app.kubernetes.io/name": "legacy-bridge-scte35",
                                                                 "app.kubernetes.io/instance": "legacy-bridge-scte35"})
        self.assertEqual(scte["Service/legacy-bridge-scte35"]["spec"]["selector"], d["spec"]["selector"]["matchLabels"])
        self.assertNotEqual(d["spec"]["selector"]["matchLabels"], alarm["Deployment/legacy-bridge"]["spec"]["selector"]["matchLabels"])
        c = container(d)
        e = env(c)
        self.assertEqual((e["BRIDGE_TABLES"], e["BRIDGE_RESYNC_SUBJECT"], e["BRIDGE_KV_BUCKET"], e["BRIDGE_START"], e["BRIDGE_VERSION"]),
                         ("scte35", "si.v1.legacy.bridge.resync.scte35", "SI_LEGACY_BRIDGE", "latest", "1.1.1"))
        self.assertEqual(d["spec"]["strategy"]["type"], "Recreate")
        self.assertEqual(d["spec"]["replicas"], 1)
        vols = d["spec"]["template"]["spec"]["volumes"]
        self.assertEqual(vols[0]["persistentVolumeClaim"], {"claimName": "legacy-core-data", "readOnly": True})
        self.assertEqual([m["readOnly"] for m in c["volumeMounts"] if m["name"] == "legacy-data"], [True])
        # the alarm release is the same chart with the defaults: tables alarms
        self.assertEqual(env(container(alarm["Deployment/legacy-bridge"]))["BRIDGE_TABLES"], "alarms")
        self.assertEqual(env(container(alarm["Deployment/legacy-bridge"]))["BRIDGE_RESYNC_SUBJECT"], "si.v1.legacy.bridge.resync.alarms")

    def test_app_version_is_1_1_1(self):
        self.assertIn('appVersion: "1.1.1"', (self.chart / "Chart.yaml").read_text())
        self.assertEqual((ROOT / "services" / "legacy-bridge" / "VERSION").read_text().strip(), "1.1.1")


@needs_helm
class TsAnalysisChart(unittest.TestCase):
    chart = ROOT / "deploy" / "ts-analysis"

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="c8-helm-"))
        cls.old = git_chart("deploy/ts-analysis", cls.tmp)

    def render(self, chart: Path, *args: str) -> str:
        return helm(*IMG, *args, chart=chart, name="ts-analysis", namespace="streaminsight-ingest")

    def test_lint(self):
        self.assertIn("0 chart(s) failed", helm(*IMG, chart=self.chart, cmd="lint"))

    def test_default_adds_only_an_empty_owner_list_and_the_version(self):
        old = self.render(self.old).splitlines()
        new = self.render(self.chart).splitlines()
        changed = [l[1:].strip() for l in difflib.unified_diff(old, new, lineterm="", n=0) if l[:1] in "+-" and l[:3] not in ("+++", "---")]
        added = [l for l in changed if "DB_OWNERS" in l]
        self.assertEqual(added, ['- { name: TA_DB_OWNERS, value: "[]" }'])
        rest = {l.replace("1.1.1", "X").replace("1.0.1", "X") for l in changed if "DB_OWNERS" not in l}
        self.assertTrue(all("X" in l and ("version" in l.lower() or "TA_VERSION" in l) for l in rest), rest)

    def test_owners_value_reaches_the_api_only(self):
        owners = [{"name": "scte35-service", "url": "http://scte35-service-api.streaminsight-staging.svc", "table": "scte35"}]
        objs = kinds(docs(self.render(self.chart, "--set-json", "config.dbOwners=" + json.dumps(owners))))
        api = env(container(objs["Deployment/ts-analysis-api"]))
        self.assertEqual(json.loads(api["TA_DB_OWNERS"]), owners)
        worker = env(objs["ScaledJob/ts-analysis-worker"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0])
        self.assertNotIn("TA_DB_OWNERS", worker)                               # only the API pods run the facade


if __name__ == "__main__":
    unittest.main()
