"""Helm lint/template tests for deploy/node-agent and deploy/health-service (no cluster). Needs `helm` and PyYAML; skipped otherwise.
    python -m unittest tests.cycle15.test_helm
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:                      # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
NA, HS = ROOT / "deploy" / "node-agent", ROOT / "deploy" / "health-service"
SCRATCH = ROOT / "tests" / "cycle15" / "scratch-values.yaml"
HELM = shutil.which("helm")
IMG = ["--set", "image.repository=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/x", "--set", "image.tag=1.0.0-abc1234"]
needs_helm = unittest.skipUnless(HELM and yaml, "helm and PyYAML are needed")


def template(chart: Path, *args: str, name: str, ns: str = "streaminsight-ingest", values: Path | None = None) -> list[dict]:
    argv = [HELM, "template", name, str(chart), "-n", ns, *IMG, *(["-f", str(values)] if values else []), *args]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def kinds(docs: list[dict]) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


def fails(chart: Path, *args: str, name: str, **kw) -> str:
    try:
        template(chart, *args, name=name, **kw)
    except AssertionError as exc:
        return str(exc)
    raise AssertionError("expected helm to fail")


def env(container: dict) -> dict:
    return {e["name"]: e.get("value") for e in container["env"]}


@needs_helm
class NodeAgent(unittest.TestCase):
    def setUp(self):
        self.k = kinds(template(NA, name="node-agent"))
        self.ds = self.k["DaemonSet/node-agent"]
        self.spec = self.ds["spec"]["template"]["spec"]
        self.c = self.spec["containers"][0]

    def test_lint(self):
        out = subprocess.run([HELM, "lint", str(NA), *IMG], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_objects(self):
        self.assertEqual(set(self.k), {"DaemonSet/node-agent", "ServiceAccount/node-agent"})            # no Role, no ClusterRole, no Secret: it never talks to the API

    def test_pod_shape_is_the_designed_one(self):
        s = self.spec
        self.assertTrue(s["hostNetwork"])
        self.assertEqual(s["dnsPolicy"], "ClusterFirstWithHostNet")
        self.assertFalse(s["hostPID"] or s["hostIPC"])
        self.assertIs(s["automountServiceAccountToken"], False)
        self.assertIs(self.k["ServiceAccount/node-agent"]["automountServiceAccountToken"], False)
        self.assertEqual(s["priorityClassName"], "si-probe")
        sc = self.c["securityContext"]
        self.assertEqual((sc["runAsNonRoot"], sc["runAsUser"], sc["readOnlyRootFilesystem"], sc["allowPrivilegeEscalation"]), (True, 10001, True, False))
        self.assertEqual(sc["capabilities"], {"drop": ["ALL"]})
        self.assertEqual((sc["seccompProfile"]["type"], sc["appArmorProfile"]["type"]), ("RuntimeDefault", "RuntimeDefault"))
        self.assertNotIn("privileged", sc)
        self.assertEqual(self.ds["spec"]["updateStrategy"]["rollingUpdate"]["maxUnavailable"], 1)

    def test_only_cgroup_and_the_node_disk_are_mounted_and_all_read_only(self):
        paths = {v["name"]: v["hostPath"]["path"] for v in self.spec["volumes"] if "hostPath" in v}
        self.assertEqual(sorted(paths.values()), ["/sys/fs/cgroup", "/var/lib/rancher/k3s/storage"])
        mounts = {m["name"]: m for m in self.c["volumeMounts"]}
        for name in paths:
            self.assertTrue(mounts[name]["readOnly"], name)
        self.assertTrue(all(v["hostPath"]["type"] == "Directory" for v in self.spec["volumes"] if "hostPath" in v))
        self.assertFalse(any(v.get("hostPath", {}).get("path") in ("/", "/proc", "/etc", "/var/run") for v in self.spec["volumes"]))

    def test_env_and_probe(self):
        e = env(self.c)
        self.assertEqual((e["NA_INTERVAL_S"], e["NA_HTTP_PORT"], e["NA_KV_BUCKET"], e["NA_POD_CGROUP_ROOT"]), ("5", "9479", "NODE_STATE", "/host/cgroup"))
        self.assertEqual(json.loads(e["NA_NODE_DISKS"]), [{"display": "node:/var/lib/rancher/k3s/storage", "label": "Database", "mount": "/host/disks/database"}])
        self.assertIn("veth", e["NA_NIC_EXCLUDE"])
        self.assertEqual(next(x for x in self.c["env"] if x["name"] == "NODE_NAME")["valueFrom"]["fieldRef"]["fieldPath"], "spec.nodeName")
        self.assertEqual(self.c["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertNotIn("readinessProbe", self.c)

    def test_managed_clouds_mount_only_the_cgroup(self):
        spec = kinds(template(NA, "--set-json", "nodeDisks=[]", name="node-agent"))["DaemonSet/node-agent"]["spec"]["template"]["spec"]
        self.assertEqual([v["hostPath"]["path"] for v in spec["volumes"] if "hostPath" in v], ["/sys/fs/cgroup"])

    def test_the_chart_refuses_to_widen_the_host_access(self):
        for bad in ("/", "/etc", "/proc/1", "/var/run/containerd", "/run", "/var/lib/kubelet", "relative", "/var/lib/rancher/k3s/../../.."):
            with self.subTest(bad):
                msg = fails(NA, "--set-json", 'nodeDisks=[{"label":"x","hostPath":"%s"}]' % bad, name="node-agent")
                self.assertRegex(msg, "nodeDisks hostPath")

    def test_scratch_release_needs_its_own_bucket(self):
        self.assertIn("kvBucket", fails(NA, "--set", "scratch=true", name="node-agent"))
        template(NA, "--set", "scratch=true", "--set", "config.kvBucket=NODE_STATE_C15", name="node-agent")


@needs_helm
class HealthService(unittest.TestCase):
    def setUp(self):
        self.k = kinds(template(HS, name="health-service"))
        self.d = self.k["Deployment/health-service"]
        self.spec = self.d["spec"]["template"]["spec"]
        self.c = self.spec["containers"][0]

    def test_lint(self):
        out = subprocess.run([HELM, "lint", str(HS), *IMG], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_objects_routes_are_off(self):
        names = set(self.k)
        self.assertNotIn("HTTPRoute/health-service", names)
        self.assertNotIn("HTTPRoute/health-service-db", names)
        for n in ("Deployment/health-service", "Service/health-service", "PodDisruptionBudget/health-service", "HorizontalPodAutoscaler/health-service", "ServiceAccount/health-service",
                  "Job/health-service-migrate", "NetworkPolicy/health-service", "Role/health-service", "RoleBinding/health-service", "Role/health-service-livesources",
                  "ClusterRole/streaminsight-ingest-health-service-nodes"):
            self.assertIn(n, names)

    def test_pod_is_restricted_compatible(self):
        s = self.spec
        self.assertEqual((s["securityContext"]["runAsNonRoot"], s["securityContext"]["seccompProfile"]["type"]), (True, "RuntimeDefault"))
        sc = self.c["securityContext"]
        self.assertEqual((sc["runAsNonRoot"], sc["readOnlyRootFilesystem"], sc["allowPrivilegeEscalation"], sc["capabilities"]), (True, True, False, {"drop": ["ALL"]}))
        self.assertFalse(s.get("hostNetwork") or s.get("hostPID") or s.get("hostIPC"))
        self.assertFalse(any("hostPath" in v for v in s["volumes"]))
        self.assertEqual(self.d["spec"]["strategy"]["rollingUpdate"], {"maxUnavailable": 0, "maxSurge": 1})
        self.assertNotIn("replicas", self.d["spec"])                                             # the HPA owns the replica count

    def test_pvcs_are_mounted_read_only(self):
        claims = {v["name"]: v["persistentVolumeClaim"] for v in self.spec["volumes"] if "persistentVolumeClaim" in v}
        self.assertEqual(sorted(c["claimName"] for c in claims.values()), ["media-inspector-cache", "si-media"])     # si-media once, shared by two mounts
        self.assertTrue(all(c["readOnly"] for c in claims.values()))
        mounts = [m for m in self.c["volumeMounts"] if m["mountPath"].startswith("/mnt/")]
        self.assertEqual(len(mounts), 2)   # cycle 19: each PVC mounted once at its root
        self.assertTrue(all(m["readOnly"] for m in mounts))

    def test_env(self):
        e = env(self.c)
        self.assertEqual((e["HS_DB_POOL_MAX"], e["HS_DB_POOL_API"], e["HS_EVENT_SUBJECT"], e["HS_LEASE_NAME"], e["HS_KV_NODE_STATE"]), ("5", "2", "shadow", "health-service", "NODE_STATE"))
        owners = json.loads(e["HS_OWNERS"])
        self.assertEqual([o["name"] for o in owners], ["legacy-core", "ts-analysis", "alarm-service", "scte35-service", "metrics-service"])
        self.assertEqual(owners[4]["map"], {"samples_1s": "metrics", "pid_1m": "pid_metrics", "srt_1m": "srt_metrics"})
        self.assertEqual({d["label"]: d["mount"] for d in json.loads(e["HS_DISKS"])}, {"Captures": "/mnt/si-media/captures", "Uploads": "/mnt/si-media/uploads", "Cache": "/mnt/media-inspector-cache"})
        self.assertEqual(next(x for x in self.c["env"] if x["name"] == "HS_DB_URL")["valueFrom"]["secretKeyRef"], {"name": "health-service-db", "key": "uri"})
        self.assertEqual(self.c["readinessProbe"]["httpGet"]["path"], "/readyz")

    def test_rbac_is_read_only_with_no_dangerous_resources(self):
        docs = template(HS, name="health-service")                     # NOT kinds(): the pods Role has the same name in three namespaces
        rules = []
        for doc in docs:
            if doc["kind"] in ("Role", "ClusterRole"):
                rules += [(doc["metadata"].get("namespace", "cluster"), r) for r in doc["rules"]]
        for _ns, r in rules:
            for res in r["resources"]:
                self.assertNotIn(res, ("nodes/proxy", "pods/exec", "secrets", "pods/portforward", "pods/attach"))
            if "livesources" in r["resources"] or "nodes" in r["resources"] or "pods" in r["resources"]:
                self.assertEqual(sorted(r["verbs"]), ["get", "list", "watch"])
        pod_roles = {d["metadata"]["namespace"] for d in docs if d["kind"] == "Role" and d["metadata"]["name"] == "health-service-pods"}
        self.assertEqual(pod_roles, {"streaminsight-staging", "streaminsight-ingest", "streaminsight-data"})
        lease = next(r for _n, r in rules if "leases" in r["resources"] and r["verbs"] == ["get", "update"])
        self.assertEqual(lease["resourceNames"], ["health-service"])

    def test_migrate_hook(self):
        j = self.k["Job/health-service-migrate"]
        self.assertEqual(j["metadata"]["annotations"]["helm.sh/hook"], "pre-install,pre-upgrade")
        self.assertEqual(j["spec"]["template"]["spec"]["containers"][0]["args"], ["migrate"])
        self.assertNotIn("Job/health-service-migrate", kinds(template(HS, "--set", "database.migrate=false", name="health-service")))

    def test_network_policy_isolates_the_destructive_endpoint(self):
        np = self.k["NetworkPolicy/health-service"]["spec"]
        self.assertEqual(sorted(np["policyTypes"]), ["Egress", "Ingress"])
        sources = np["ingress"][0]["from"]
        self.assertEqual(len(sources), 3)                                                          # the gateway, the labelled client pods, the node (kubelet)
        self.assertIn({"streaminsight.io/health-client": "true"}, [s.get("podSelector", {}).get("matchLabels") for s in sources])

    def test_routes_when_enabled(self):
        k = kinds(template(HS, "--set", "route.enabled=true", "--set", "dbRoute.enabled=true", name="health-service"))
        r = k["HTTPRoute/health-service"]
        got = {(m["path"]["type"], m["path"]["value"]) for m in r["spec"]["rules"][0]["matches"]}
        self.assertEqual(got, {("Exact", "/api/health"), ("Exact", "/api/interfaces"), ("Exact", "/api/status"), ("PathPrefix", "/v1/health"), ("PathPrefix", "/v1/interfaces"),
                               ("Exact", "/metrics/channels"),     # 2.6.0: channel states for Prometheus
                               ("PathPrefix", "/v1/status"), ("PathPrefix", "/v1/maintenance"),
                               ("PathPrefix", "/api/cache")})   # cycle 24: Admin > Maintenance "Media cache"
        db = k["HTTPRoute/health-service-db"]
        self.assertEqual([(m["path"]["type"], m["path"]["value"]) for m in db["spec"]["rules"][0]["matches"]], [("Exact", "/api/database")])
        self.assertEqual(db["spec"]["parentRefs"][0], {"name": "streaminsight", "namespace": "streaminsight-staging"})
        only_db = kinds(template(HS, "--set", "dbRoute.enabled=true", name="health-service"))
        self.assertNotIn("HTTPRoute/health-service", only_db)
        self.assertIn("HTTPRoute/health-service-db", only_db)

    def test_graceful_stop_budget_and_env(self):                                                      # D-5
        e = env(self.c)
        self.assertEqual((e["HS_HTTP_GRACE_S"], e["HS_HTTP_INFLIGHT_S"], e["HS_DRAIN_S"]), ("6", "10", "5"))
        self.assertGreaterEqual(self.spec["terminationGracePeriodSeconds"], 6 + 10 + 5)
        self.assertNotIn("lifecycle", self.c)                         # no preStop sleep: it would delay the SIGTERM and the Lease release
        self.assertIn("terminationGracePeriodSeconds", fails(HS, "--set", "terminationGracePeriodSeconds=15", name="health-service"))

    def test_chart_and_app_version(self):                                                             # 1.0.1 fix release
        import yaml as _y
        chart = _y.safe_load((HS / "Chart.yaml").read_text())
        self.assertEqual(chart["appVersion"], (ROOT / "services" / "health-service" / "VERSION").read_text().strip())
        ts = _y.safe_load((ROOT / "deploy" / "ts-analysis" / "Chart.yaml").read_text())
        self.assertEqual(ts["appVersion"], (ROOT / "services" / "ts-analysis" / "VERSION").read_text().strip())

    def test_guards(self):
        self.assertIn("hard-capped", fails(HS, "--set", "database.poolMax=6", name="health-service"))
        self.assertIn("eventSubject", fails(HS, "--set", "config.eventSubject=x", name="health-service"))
        self.assertIn("nodeInMessage", fails(HS, "--set", "config.nodeInMessage=x", name="health-service"))
        self.assertIn("scratch", fails(HS, "--set", "scratch=true", name="health-service"))          # scratch with the main schema, buckets and subjects

    def test_scratch_values_render_with_no_routes_no_pvc_and_stub_owners(self):
        docs = template(HS, name="health-service-c15", ns="si-c15-scratch", values=SCRATCH)
        k = kinds(docs)
        self.assertFalse([n for n in k if n.startswith("HTTPRoute")])
        spec = k["Deployment/health-service-c15"]["spec"]["template"]["spec"]
        self.assertFalse(any("persistentVolumeClaim" in v for v in spec["volumes"]))
        e = env(spec["containers"][0])
        self.assertEqual((e["HS_KV_NODE_STATE"], e["HS_DB_SCHEMA"], e["HS_EVENT_SUBJECT_LIVE"], e["HS_LEASE_NAME"]), ("NODE_STATE_C15", "hs15scratch", "si.v1.health.c15.event", "health-service-c15"))
        self.assertTrue(all("si15-stubs" in o["url"] for o in json.loads(e["HS_OWNERS"])))
        self.assertNotIn("HorizontalPodAutoscaler/health-service-c15", k)
        pods_roles = [d for d in docs if d["kind"] == "Role" and d["metadata"]["name"] == "health-service-c15-pods"]
        self.assertEqual([d["metadata"]["namespace"] for d in pods_roles], ["si-c15-scratch"])       # only the scratch namespace

    def test_scratch_refuses_routes_and_shared_names(self):
        for extra, text in ((["--set", "route.enabled=true"], "route"), (["--set", "database.schema=public"], "schema"), (["--set", "config.kvNodeState=NODE_STATE"], "kvNodeState"),
                            (["--set", "config.eventSubjectLive=si.v1.health.event"], "event subjects"), (["--set", "config.kvSourceState=SOURCE_STATE"], "kvSourceState")):
            with self.subTest(extra):
                self.assertIn(text, fails(HS, *extra, name="health-service-c15", ns="si-c15-scratch", values=SCRATCH))


if __name__ == "__main__":
    unittest.main()
