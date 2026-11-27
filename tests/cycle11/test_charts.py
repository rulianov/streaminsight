"""Cycle 11 chart checks that need no cluster: `helm lint`, `helm template` renderings and the route / RBAC / security invariants of
docs/design/cycle11-source-registry.md sections 7 and 9.

    python -m unittest tests.cycle11.test_charts        (from the repository root; needs helm and PyYAML)
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
IMAGE = ["--set", "image.repository=123.dkr.ecr.us-east-1.amazonaws.com/x", "--set", "image.tag=1.0.0-abc1234"]
have_helm = unittest.skipUnless(shutil.which("helm"), "helm is not installed")


def render(chart: str, *sets: str, namespace: str = "streaminsight-staging") -> list[dict]:
    args = ["helm", "template", "rel", str(DEPLOY / chart), "-n", namespace, *IMAGE]
    for item in sets:
        args += ["--set", item]
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def kinds(docs: list[dict], kind: str) -> list[dict]:
    return [d for d in docs if d["kind"] == kind]


def matches(route: dict) -> set[tuple[str, str, str | None]]:
    return {(m["path"]["type"], m["path"]["value"], m.get("method")) for rule in route["spec"]["rules"] for m in rule["matches"]}


@have_helm
class LintTests(unittest.TestCase):
    def test_helm_lint(self):
        for chart in ("source-registry", "probe-gateway"):
            out = subprocess.run(["helm", "lint", str(DEPLOY / chart), *IMAGE], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            for extra in (["--set", "route.enabled=true"], ["--set", "route.enabled=true", "--set", "route.methodSplit=false"],
                          ["--set", "autoscaling.enabled=false"]):
                out = subprocess.run(["helm", "lint", str(DEPLOY / chart), *IMAGE, *extra], capture_output=True, text=True)
                self.assertEqual(out.returncode, 0, f"{chart} {extra}: {out.stdout}{out.stderr}")

    def test_image_is_required(self):
        for chart in ("source-registry", "probe-gateway"):
            out = subprocess.run(["helm", "template", "x", str(DEPLOY / chart)], capture_output=True, text=True)
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("image.repository is required", out.stderr)


@have_helm
class RouteTests(unittest.TestCase):
    def test_routes_are_off_by_default(self):
        for chart in ("source-registry", "probe-gateway"):
            self.assertEqual(kinds(render(chart), "HTTPRoute"), [])

    def test_method_split_rendering(self):
        registry = matches(kinds(render("source-registry", "route.enabled=true"), "HTTPRoute")[0])
        gateway = matches(kinds(render("probe-gateway", "route.enabled=true"), "HTTPRoute")[0])
        self.assertEqual(registry, {("PathPrefix", "/api/streams", "POST"), ("PathPrefix", "/api/streams", "DELETE"),
                                    ("Exact", "/api/inputs/export", None), ("Exact", "/api/inputs/import", None),
                                    ("Exact", "/api/inputs/apply", None), ("PathPrefix", "/v1/sources", None)})
        self.assertEqual(gateway, {("PathPrefix", "/api/streams", "GET"), ("PathPrefix", "/api/streams", "HEAD"),
                                   ("Exact", "/api/capture", "POST"), ("Exact", "/api/capture/stop", None),
                                   ("Exact", "/api/capture/trigger", None), ("PathPrefix", "/v1/probe", None)})
        # the two services never claim the same (type, path, method) and the /api/streams methods are disjoint
        self.assertEqual(registry & gateway, set())
        self.assertEqual({m for t, p, m in registry if p == "/api/streams"} & {m for t, p, m in gateway if p == "/api/streams"}, set())

    def test_no_method_matching_fallback(self):
        registry = matches(kinds(render("source-registry", "route.enabled=true", "route.methodSplit=false"), "HTTPRoute")[0])
        gateway = matches(kinds(render("probe-gateway", "route.enabled=true", "route.methodSplit=false"), "HTTPRoute")[0])
        self.assertNotIn("/api/streams", {p for t, p, m in registry})                         # the registry steps aside ...
        self.assertIn(("PathPrefix", "/api/streams", None), gateway)                          # ... the gateway takes every method
        self.assertTrue(all(m is None for t, p, m in gateway if p == "/api/streams"))

    def test_forbidden_claims_and_backends(self):
        forbidden = {"/", "/api", "/v1", "/api/capture", "/api/inputs", "/api/status", "/api/health", "/api/interfaces", "/api/database",
                     "/api/notifications", "/api/alarms", "/api/scte35", "/api/metrics"}
        for chart, backend in (("source-registry", "source-registry-api"), ("probe-gateway", "probe-gateway")):
            route = kinds(render(chart, "route.enabled=true"), "HTTPRoute")[0]
            for t, p, m in matches(route):
                if p == "/api/capture":
                    self.assertEqual((t, m), ("Exact", "POST"))                               # Exact /api/capture only with a method
                else:
                    self.assertNotIn(p, forbidden, f"{chart} claims {t} {p}")
            self.assertEqual(route["spec"]["rules"][0]["backendRefs"], [{"name": backend, "port": 80}])
            self.assertEqual(route["spec"]["parentRefs"], [{"name": "streaminsight", "namespace": "streaminsight-staging"}])

    def test_no_conflict_with_the_routes_of_other_charts(self):
        """Every (type, path, method) claimed by the new routes is unique across all charts that render a route offline."""
        mine = {}
        for chart in ("source-registry", "probe-gateway"):
            for key in matches(kinds(render(chart, "route.enabled=true"), "HTTPRoute")[0]):
                mine[key] = chart
        rendered = 0
        for chart_dir in sorted(DEPLOY.iterdir()):
            if chart_dir.name in ("source-registry", "probe-gateway") or not (chart_dir / "Chart.yaml").exists():
                continue
            out = subprocess.run(["helm", "template", "x", str(chart_dir), "-n", "streaminsight-staging", *IMAGE,
                                  "--set", "route.enabled=true", "--set", "database.secretName=x"], capture_output=True, text=True)
            if out.returncode:
                continue                                   # a chart that needs more required values than these: not comparable offline
            for doc in yaml.safe_load_all(out.stdout):
                if doc and doc["kind"] == "HTTPRoute":
                    rendered += 1
                    for key in matches(doc):
                        if key in mine:
                            self.fail(f"{chart_dir.name} and {mine[key]} both claim {key}")
        self.assertGreaterEqual(rendered, 1)


@have_helm
class RbacTests(unittest.TestCase):
    @staticmethod
    def verbs(docs, role):
        out = {}
        for rule in next(d for d in kinds(docs, "Role") if d["metadata"]["name"] == role)["rules"]:
            for resource in rule["resources"]:
                out.setdefault((tuple(rule.get("apiGroups", [])), resource, tuple(rule.get("resourceNames", []))), set()).update(rule["verbs"])
        return out

    def test_nobody_can_read_secrets_and_the_gateway_only_reads_livesources(self):
        for sets in ([], ["rbac.write=true"], ["rbac.write=true", "config.namespace=si-c11-scratch"]):
            docs = render("source-registry", *sets)
            for role in ("source-registry", "source-registry-follower"):
                for (groups, resource, names), verbs in self.verbs(docs, role).items():
                    if resource == "secrets":
                        self.assertFalse(verbs & {"get", "list", "watch"} and not names, f"{role} {names} {verbs}")
                        if names:
                            self.assertEqual((names, verbs), (("source-registry-journal",), {"get"}))
        gateway = render("probe-gateway")
        self.assertEqual(self.verbs(gateway, "probe-gateway"), {(("streaminsight.io",), "livesources", ()): {"get", "list", "watch"}})

    def test_api_is_read_only_unless_rbac_write(self):
        read_only = self.verbs(render("source-registry"), "source-registry")
        self.assertEqual(read_only, {(("streaminsight.io",), "livesources", ()): {"get", "list", "watch"},
                                     (("coordination.k8s.io",), "leases", ("source-registry-follower",)): {"get"}})
        writing = self.verbs(render("source-registry", "rbac.write=true"), "source-registry")
        self.assertEqual(writing[(("streaminsight.io",), "livesources", ())] & {"create", "patch", "update", "delete"},
                         {"create", "patch", "update", "delete"})
        self.assertEqual(writing[(("", ), "secrets", ())], {"create", "patch", "delete"})

    def test_follower_role_and_binding(self):
        docs = render("source-registry")
        verbs = self.verbs(docs, "source-registry-follower")
        self.assertEqual(verbs[(("",), "secrets", ())], {"create", "patch", "delete"})
        self.assertTrue({"get", "list", "watch", "create", "patch", "update", "delete"} <= verbs[(("streaminsight.io",), "livesources", ())])
        bindings = {d["metadata"]["name"]: d for d in kinds(docs, "RoleBinding")}
        self.assertEqual(bindings["source-registry"]["subjects"], [{"kind": "ServiceAccount", "name": "source-registry", "namespace": "streaminsight-staging"}])
        self.assertEqual(bindings["source-registry"]["metadata"]["namespace"], "streaminsight-ingest")      # cross-namespace binding
        self.assertEqual(bindings["source-registry-follower"]["subjects"][0]["namespace"], "streaminsight-ingest")

    def test_scratch_namespace_moves_roles_and_cr_namespace(self):
        docs = render("source-registry", "config.namespace=si-c11-scratch", "config.mode=primary", "rbac.write=true", "follower.enabled=false",
                      namespace="si-c11-scratch")
        self.assertEqual({d["metadata"]["namespace"] for d in kinds(docs, "Role")}, {"si-c11-scratch"})
        api = next(d for d in kinds(docs, "Deployment") if d["metadata"]["name"] == "source-registry-api")
        env = {e["name"]: e.get("value") for e in api["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual((env["REG_MODE"], env["REG_NAMESPACE"]), ("primary", "si-c11-scratch"))
        self.assertEqual([d["metadata"]["name"] for d in kinds(docs, "Deployment")], ["source-registry-api"])        # follower off


@have_helm
class WorkloadTests(unittest.TestCase):
    def test_follower_is_a_read_only_root_singleton_on_the_legacy_pvc(self):
        docs = render("source-registry")
        follower = next(d for d in kinds(docs, "Deployment") if d["metadata"]["name"] == "source-registry-follower")
        spec = follower["spec"]
        self.assertEqual((follower["metadata"]["namespace"], spec["replicas"], spec["strategy"]["type"]), ("streaminsight-ingest", 1, "Recreate"))
        pod = spec["template"]["spec"]
        container = pod["containers"][0]
        self.assertEqual(pod["securityContext"]["runAsUser"], 0)
        self.assertEqual(container["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}})
        volume = next(v for v in pod["volumes"] if v["name"] == "legacy-data")
        self.assertEqual(volume["persistentVolumeClaim"], {"claimName": "legacy-core-data", "readOnly": True})
        mount = next(m for m in container["volumeMounts"] if m["name"] == "legacy-data")
        self.assertEqual((mount["mountPath"], mount["readOnly"]), ("/legacy", True))
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["FOL_CONFIG_PATH"], "/legacy/config/config.json")
        self.assertEqual(pod["serviceAccountName"], "source-registry-follower")
        self.assertEqual({d["metadata"]["name"]: d["metadata"].get("namespace") for d in kinds(docs, "Service")},
                         {"source-registry-api": None, "source-registry-follower": "streaminsight-ingest"})

    def test_api_and_gateway_baseline(self):
        for chart, name, replicas_hpa in (("source-registry", "source-registry-api", (2, 4, 150)), ("probe-gateway", "probe-gateway", (2, 6, 100))):
            docs = render(chart)
            deployment = next(d for d in kinds(docs, "Deployment") if d["metadata"]["name"] == name)
            self.assertNotIn("replicas", deployment["spec"])                                    # the HPA owns them
            self.assertEqual(deployment["spec"]["strategy"]["rollingUpdate"], {"maxUnavailable": 0, "maxSurge": 1})
            pod = deployment["spec"]["template"]["spec"]
            self.assertEqual((pod["securityContext"]["runAsUser"], pod["securityContext"]["runAsNonRoot"]), (10001, True))
            security = pod["containers"][0]["securityContext"]
            self.assertEqual((security["readOnlyRootFilesystem"], security["capabilities"], security.get("appArmorProfile")), (True, {"drop": ["ALL"]}, None))
            hpa = kinds(docs, "HorizontalPodAutoscaler")[0]["spec"]
            self.assertEqual((hpa["minReplicas"], hpa["maxReplicas"], hpa["metrics"][0]["resource"]["target"]["averageUtilization"]), replicas_hpa)
            self.assertEqual(kinds(docs, "PodDisruptionBudget")[0]["spec"]["minAvailable"], 1)
            self.assertEqual(pod["containers"][0]["readinessProbe"]["httpGet"]["path"], "/readyz")

    def test_app_armor_toggles_and_no_hpa_variant(self):
        docs = render("source-registry", "api.appArmorUnconfined=true", "follower.appArmorUnconfined=true", "autoscaling.enabled=false")
        for deployment in kinds(docs, "Deployment"):
            self.assertEqual(deployment["spec"]["template"]["spec"]["containers"][0]["securityContext"]["appArmorProfile"], {"type": "Unconfined"})
        self.assertEqual(kinds(docs, "HorizontalPodAutoscaler"), [])
        api = next(d for d in kinds(docs, "Deployment") if d["metadata"]["name"] == "source-registry-api")
        self.assertEqual(api["spec"]["replicas"], 2)
        gateway = render("probe-gateway", "appArmorUnconfined=true", "autoscaling.enabled=false", "replicaCount=3")
        deployment = kinds(gateway, "Deployment")[0]
        self.assertEqual((deployment["spec"]["replicas"], deployment["spec"]["template"]["spec"]["containers"][0]["securityContext"]["appArmorProfile"]),
                         (3, {"type": "Unconfined"}))

    def test_env_values_render_without_helm_float_artifacts(self):
        docs = render("source-registry", "config.historyOwners=[{\"name\":\"alarm-service\"\\,\"url\":\"http://a\"}]")
        api = next(d for d in kinds(docs, "Deployment") if d["metadata"]["name"] == "source-registry-api")
        env = {e["name"]: e.get("value") for e in api["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual((env["REG_MIRROR_WAIT_S"], env["REG_FOLLOWER_STALE_S"], env["REG_HTTP_PORT"]), ("3", "30", "8080"))
        self.assertNotRegex(" ".join(str(v) for v in env.values()), r"\de\+\d")
        gateway = next(d for d in kinds(render("probe-gateway"), "Deployment"))
        genv = {e["name"]: e.get("value") for e in gateway["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual((genv["PG_PROXY_TIMEOUT_S"], genv["PG_THUMB_TTL_S"], genv["PG_NAMESPACE"], genv["PG_HISTORY_URL"]), ("75", "1", "streaminsight-ingest", ""))
        env_all = " ".join(str(v) for v in genv.values())
        self.assertNotRegex(env_all, r"\de\+\d")


if __name__ == "__main__":
    unittest.main()
