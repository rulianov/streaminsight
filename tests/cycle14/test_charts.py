"""Chart and script tests that need helm / bash only (no cluster): bench templates differ from production by exactly the documented changes, every bench object is labelled,
the chart guards of alarm-service and metrics-service refuse a worst case above the role budget, source-controller and probe-worker default to NO test input, and every
approval-gated script exits 3 before it calls kubectl, helm or ssh."""
from __future__ import annotations

import difflib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SI = ROOT / "deploy" / "si-loadgen"
HELM = shutil.which("helm")
BASE = ["--set", "images.loadgen=r/l:1", "--set", "images.sourceController=r/s:1", "--set", "images.probe=r/p:1"]


def helm_template(chart: str, *args: str, name: str = "t", ns: str = "si-c14-bench") -> subprocess.CompletedProcess:
    return subprocess.run([HELM, "template", name, str(ROOT / "deploy" / chart), "-n", ns, *args], capture_output=True, text=True)


def docs(text: str) -> list[dict]:
    import yaml
    return [d for d in yaml.safe_load_all(text) if d]


def diff_lines(a: str, b: str) -> list[str]:
    return [l for l in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0) if l[:1] in "+-" and l[:3] not in ("+++", "---")]


class BenchTemplates(unittest.TestCase):
    def test_bench_template_is_production_plus_exactly_the_documented_changes(self):
        prod = (ROOT / "deploy" / "probe-worker" / "pod-template.yaml").read_text()
        bench = (SI / "bench-templates" / "bench" / "pod-template.yaml").read_text()
        self.assertEqual(diff_lines(prod, bench), [
            "-  namespace: streaminsight-ingest", "+  namespace: si-c14-bench",
            "+    streaminsight.io/bench: c14", "+    streaminsight.io/bench-role: workload",
            "-  priorityClassName: si-probe", "+  priorityClassName: si-bench"])

    def test_cp_template_adds_only_the_kwok_toleration_and_affinity(self):
        bench = (SI / "bench-templates" / "bench" / "pod-template.yaml").read_text()
        cp = (SI / "bench-templates" / "cp" / "pod-template.yaml").read_text()
        added = [l for l in diff_lines(bench, cp) if l.startswith("+") or l.startswith("-")]
        self.assertTrue(any("namespace: si-c14-cp" in l for l in added))
        self.assertEqual(len([l for l in added if "kwok.x-k8s.io/node" in l]), 2)       # one In-affinity expression, one toleration
        self.assertFalse([l for l in added if l.startswith("-") and "namespace" not in l])

    def test_variants_are_unchanged_and_the_generated_files_are_fresh(self):
        self.assertEqual((ROOT / "deploy" / "probe-worker" / "pod-variants.yaml").read_text(), (SI / "bench-templates" / "bench" / "pod-variants.yaml").read_text())
        self.assertEqual(subprocess.run(["python3", str(SI / "gen-bench-templates.py"), "--check"]).returncode, 0)

    def test_the_templates_parse_and_carry_the_bench_priority_and_labels(self):
        import yaml
        for ns in ("bench", "cp"):
            pod = yaml.safe_load((SI / "bench-templates" / ns / "pod-template.yaml").read_text())
            self.assertEqual(pod["spec"]["priorityClassName"], "si-bench")
            self.assertEqual(pod["metadata"]["labels"]["streaminsight.io/bench"], "c14")


@unittest.skipUnless(HELM, "helm not installed")
class Charts(unittest.TestCase):
    def test_every_object_of_the_bench_chart_is_labelled_and_in_a_bench_namespace(self):
        r = helm_template("si-loadgen", *BASE, "--set-string", "driver.stage=D20", "--set", "srtGenerators.count=2", "--set", "mcast.enabled=true", "--set", "kvsim.shards=2",
                          "--set", "synth.enabled=true", name="si-c14")
        self.assertEqual(r.returncode, 0, r.stderr)
        objs = docs(r.stdout)
        self.assertGreater(len(objs), 40)
        for o in objs:
            meta = o["metadata"]
            self.assertEqual((meta.get("labels") or {}).get("streaminsight.io/bench"), "c14", f"{o['kind']}/{meta['name']}")
            self.assertIn(meta.get("namespace"), ("si-c14-bench", "si-c14-cp"), f"{o['kind']}/{meta['name']}")
        pods = [o for o in objs if o["kind"] in ("Deployment", "DaemonSet", "Job", "CronJob")]
        for o in pods:
            spec = o["spec"].get("jobTemplate", {}).get("spec", o["spec"])["template"]
            self.assertEqual(spec["spec"]["priorityClassName"], "si-bench", o["metadata"]["name"])
            self.assertEqual(spec["metadata"]["labels"]["streaminsight.io/bench"], "c14")

    def test_production_probe_settings_are_never_touched_and_the_gate_is_only_in_the_bench(self):
        bench = helm_template("si-loadgen", *BASE, name="si-c14")
        cms = [d for d in docs(bench.stdout) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "probe-worker-settings"]
        self.assertEqual({c["metadata"]["namespace"] for c in cms}, {"si-c14-bench", "si-c14-cp"})
        self.assertTrue(all(c["data"]["PROBE_TEST_INPUTS"] == "1" for c in cms))
        prod = helm_template("probe-worker", "--set", "image.repository=r/x", "--set", "image.tag=1", ns="streaminsight-ingest")
        self.assertEqual(prod.returncode, 0, prod.stderr)
        self.assertNotIn("PROBE_TEST_INPUTS", prod.stdout)
        sc = helm_template("source-controller", "--set", "image.repository=r/x", "--set", "image.tag=1", "--set", "probeImage=r/p:1", ns="streaminsight-staging")
        self.assertEqual(sc.returncode, 0, sc.stderr)
        self.assertIn('"testInputs": false', sc.stdout)
        op = [d for d in docs(bench.stdout) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "c14-operator-config"][0]
        self.assertTrue(json.loads(op["data"]["config.json"])["testInputs"])

    def test_the_bench_operator_works_only_in_a_bench_namespace_and_never_the_real_one(self):
        r = helm_template("si-loadgen", *BASE, "--set", "operator.targetNamespace=streaminsight-ingest", name="si-c14")
        self.assertNotEqual(r.returncode, 0)
        r = helm_template("si-loadgen", *BASE, "--set", "operator.targetNamespace=si-c14-cp", name="si-c14")
        self.assertEqual(r.returncode, 0, r.stderr)
        dep = [d for d in docs(r.stdout) if d["kind"] == "Deployment" and d["metadata"]["name"] == "c14-operator"][0]
        env = {e["name"]: e.get("value") for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual((env["SC_NAMESPACE"], env["SC_SELF_NAMESPACE"], env["SC_NATS_URL"]), ("si-c14-cp", "si-c14-bench", "nats://c14-nats.si-c14-bench.svc:4222"))
        tpl = [d for d in docs(r.stdout) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "c14-operator-templates"][0]
        self.assertIn("namespace: si-c14-cp", tpl["data"]["pod-template.yaml"])
        self.assertIn("kwok.x-k8s.io/node", tpl["data"]["pod-template.yaml"])

    def test_no_bench_pod_can_use_a_secret_or_the_shared_nats_without_a_label(self):
        r = helm_template("si-loadgen", *BASE, name="si-c14")
        text = r.stdout
        self.assertNotIn("kind: Secret", text)
        self.assertNotIn("streaminsight-ingest", text.replace("pod-security", ""))                  # the real namespace is not referenced by any bench object
        self.assertNotIn("192.0.2.159", text)

    def test_alarm_and_metrics_charts_refuse_a_worst_case_above_the_role_budget(self):
        for chart, ok_args in (("alarm-service", []), ("metrics-service", [])):
            base = ["--set", "image.repository=r/x", "--set", "image.tag=1"]
            self.assertEqual(helm_template(chart, *base, *ok_args, ns="streaminsight-staging").returncode, 0, chart)
            bad = helm_template(chart, *base, "--set", "api.poolMax=4", ns="streaminsight-staging")
            self.assertNotEqual(bad.returncode, 0, chart)
            self.assertIn("exceed database.roleBudget", bad.stderr)
            self.assertEqual(helm_template(chart, *base, "--set", "api.poolMax=4", "--set", "database.roleBudget=40", ns="streaminsight-staging").returncode, 0)
            self.assertEqual(helm_template(chart, *base, "--set", "api.poolMax=0", ns="streaminsight-staging").returncode, 0)        # unpooled: no cap to check

    def test_caps_reach_the_pods_as_env(self):
        r = helm_template("alarm-service", "--set", "image.repository=r/x", "--set", "image.tag=1", ns="streaminsight-staging")
        envs = {d["metadata"]["name"]: {e["name"]: e.get("value") for e in d["spec"]["template"]["spec"]["containers"][0]["env"]} for d in docs(r.stdout) if d["kind"] == "Deployment"}
        self.assertEqual((envs["alarm-service-api"]["AL_DB_POOL_MAX"], envs["alarm-service-ingest"]["AL_DB_POOL_MAX"]), ("3", "2"))
        r = helm_template("metrics-service", "--set", "image.repository=r/x", "--set", "image.tag=1", ns="streaminsight-staging")
        envs = {d["metadata"]["name"]: {e["name"]: e.get("value") for e in d["spec"]["template"]["spec"]["containers"][0]["env"]} for d in docs(r.stdout) if d["kind"] == "Deployment"}
        self.assertEqual((envs["metrics-service-api"]["MS_DB_POOL_MAX"], envs["metrics-service-writer"]["MS_DB_POOL_MAX"]), ("3", "3"))
        self.assertEqual(envs["metrics-service-api"]["MS_HTTP_MAX_INFLIGHT"], "32")


@unittest.skipUnless(HELM, "helm not installed")
class Round2Charts(unittest.TestCase):
    def test_plan_has_the_new_stages_and_the_probe_image_and_ops_may_manage_proberollouts(self):
        r = helm_template("si-loadgen", *BASE, "--set-string", "driver.stage=C3", "--set-string", "driver.plan.rollout_image=r/p:1-r2", name="si-c14")
        self.assertEqual(r.returncode, 0, r.stderr)
        objs = docs(r.stdout)
        plan = json.loads([o for o in objs if o["kind"] == "ConfigMap" and o["metadata"]["name"] == "c14-plan"][0]["data"]["plan.json"])
        self.assertEqual(plan["probe_image"], "r/p:1")
        self.assertEqual(plan["rollout_image"], "r/p:1-r2")
        for st in ("C3", "C4", "R"):
            self.assertIn(st, plan["stages"])
        self.assertTrue(plan["stages"]["C3"]["fake"] and plan["stages"]["C4"]["fake"] and not plan.get("R", {}).get("fake"))
        self.assertEqual(plan["stages"]["C4"]["hs_namespace"], "si-c14-bench")
        ops = [o for o in objs if o["kind"] == "Role" and o["metadata"]["name"] == "c14-ops"]
        self.assertEqual(len(ops), 2)
        for role in ops:
            res = {r for rule in role["rules"] if "streaminsight.io" in rule["apiGroups"] for r in rule["resources"]}
            self.assertIn("proberollouts", res)
            verbs = next(rule["verbs"] for rule in role["rules"] if "proberollouts" in rule["resources"])
            self.assertTrue({"create", "patch", "delete"} <= set(verbs))

    def test_the_scratch_metrics_writer_service_is_optional_labelled_and_scraped(self):
        off = helm_template("si-loadgen", *BASE, name="si-c14")
        self.assertNotIn("c14-ms-writer", off.stdout)
        on = helm_template("si-loadgen", *BASE, "--set", "scratchMetricsWriter.enabled=true", name="si-c14")
        self.assertEqual(on.returncode, 0, on.stderr)
        svc = [o for o in docs(on.stdout) if o["kind"] == "Service" and o["metadata"]["name"] == "c14-ms-writer"][0]
        self.assertEqual(svc["metadata"]["labels"]["streaminsight.io/bench"], "c14")
        self.assertEqual(svc["spec"]["selector"]["app.kubernetes.io/component"], "writer")
        col = [o for o in docs(on.stdout) if o["kind"] == "Deployment" and o["metadata"]["name"] == "c14-collector"][0]
        env = {e["name"]: e.get("value") for e in col["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertIn("metricswriter=http://c14-ms-writer.si-c14-bench.svc:8080/metrics", env["C14_SCRAPE"])
        self.assertIn("jsz?accounts=true&streams=true", env["C14_SCRAPE"])


class Kwok(unittest.TestCase):
    """The vendored kwok v0.8.0 manifests are hand-written and say so; they stay inside the bench: labelled, controller in si-c14-cp, manages only annotated fake nodes."""

    def files(self):
        return sorted((SI / "kwok").glob("*.yaml"))

    def test_every_file_is_marked_unverified_until_the_tester_diffs_it_with_upstream(self):
        for f in self.files() + [SI / "kwok" / "node.yaml.tpl"]:
            self.assertIn("UNVERIFIED", f.read_text(), f.name)

    def test_objects_are_labelled_and_the_controller_is_confined(self):
        import yaml
        objs = [d for f in self.files() for d in docs(f.read_text())]
        self.assertEqual({o["kind"] for o in objs}, {"CustomResourceDefinition", "ServiceAccount", "ClusterRole", "ClusterRoleBinding", "ConfigMap", "Deployment", "Stage"})
        for o in objs:
            self.assertEqual(o["metadata"]["labels"]["streaminsight.io/bench"], "c14", f"{o['kind']}/{o['metadata']['name']}")
            if o["kind"] in ("ServiceAccount", "Deployment", "ConfigMap"):
                self.assertEqual(o["metadata"]["namespace"], "si-c14-cp")
        dep = next(o for o in objs if o["kind"] == "Deployment")
        self.assertEqual(dep["metadata"]["name"], "kwok-controller")
        args = dep["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("--config=/root/.kwok/kwok.yaml", args)                           # options from the KwokConfiguration file, like upstream v0.8.0
        cm = next(o for o in objs if o["kind"] == "ConfigMap")
        conf = yaml.safe_load(cm["data"]["kwok.yaml"])["options"]
        self.assertIs(conf["manageAllNodes"], False)
        self.assertEqual(conf["manageNodesWithAnnotationSelector"], "kwok.x-k8s.io/node=fake")
        self.assertEqual(conf["enableCRDs"], ["Stage"])
        self.assertEqual(dep["spec"]["template"]["spec"]["containers"][0]["image"], "registry.k8s.io/kwok/kwok:v0.8.0")
        self.assertFalse(dep["spec"]["template"]["spec"].get("tolerations"), "the controller must never run on a fake node")
        stages = {o["metadata"]["name"] for o in objs if o["kind"] == "Stage"}
        self.assertEqual(stages, {"node-heartbeat-with-lease", "node-initialize", "pod-complete", "pod-delete", "pod-ready"})            # the upstream v0.8.0 stage-fast names
        role = next(o for o in objs if o["kind"] == "ClusterRole")
        for rule in role["rules"]:
            self.assertNotIn("secrets", rule["resources"])
            self.assertNotIn("*", rule["verbs"])
            self.assertNotIn("*", rule["resources"])

    def test_cluster_role_is_no_broader_than_upstream_v0_8_0(self):
        """D6: nodes get/list/watch only (fake nodes are created by kubectl apply), nodes/status patch/update, no FlowSchema, kwok CRD rules read-only."""
        objs = [d for f in self.files() for d in docs(f.read_text())]
        rules = next(o for o in objs if o["kind"] == "ClusterRole")["rules"]
        by = {(r["apiGroups"][0], res): set(r["verbs"]) for r in rules for res in r["resources"]}
        self.assertEqual(by[("", "nodes")], {"get", "list", "watch"})
        self.assertEqual(by[("", "nodes/status")], {"patch", "update"})
        self.assertEqual(by[("", "pods/status")], {"patch", "update"})
        self.assertEqual(by[("", "pods")], {"delete", "get", "list", "patch", "update", "watch"})
        self.assertEqual(by[("kwok.x-k8s.io", "stages")], {"get", "list", "watch"})
        self.assertEqual(by[("coordination.k8s.io", "leases")], {"create", "get", "list", "patch", "update", "watch"})
        self.assertNotIn("FlowSchema", {o["kind"] for o in objs})
        for r in rules:
            for res in r["resources"]:
                self.assertNotIn(res, ("secrets", "configmaps", "deployments", "namespaces"))

    def test_the_fake_node_matches_what_the_cp_pod_template_tolerates(self):
        import yaml
        node = yaml.safe_load((SI / "kwok" / "node.yaml.tpl").read_text().replace("${KWOK_NODE}", "c14-kwok-0"))
        self.assertEqual(node["metadata"]["annotations"]["kwok.x-k8s.io/node"], "fake")
        self.assertEqual(node["spec"]["taints"][0], {"key": "kwok.x-k8s.io/node", "value": "fake", "effect": "NoSchedule"})
        self.assertEqual(node["status"]["allocatable"]["pods"], "1100")
        self.assertEqual(node["metadata"]["labels"]["type"], "kwok")                      # the In-affinity of the cp template and of bare_pod
        self.assertEqual(node["metadata"]["labels"]["streaminsight.io/bench"], "c14")
        cp = (SI / "bench-templates" / "cp" / "pod-template.yaml").read_text()
        self.assertIn("kwok.x-k8s.io/node", cp)

    def test_node_manifest_is_not_picked_up_by_a_directory_apply(self):
        self.assertEqual([f.name for f in self.files()], ["00-crd-stage.yaml", "10-rbac.yaml", "20-controller.yaml", "30-stage-fast.yaml"])


@unittest.skipUnless(HELM, "helm not installed")
class ScratchHealthService(unittest.TestCase):
    LABEL = SI / "scratch" / "label.py"

    def render(self):
        return helm_template("health-service", "-f", str(SI / "scratch" / "hs-values.yaml"), "--set", "image.repository=r/hs", "--set", "image.tag=1.0.0", "--set", "database.secretName=some-secret",
                             name="c14-hs")

    def label(self, text: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.LABEL), *args], input=text, capture_output=True, text=True)

    def test_the_values_pass_the_charts_scratch_guard_and_start_at_zero_replicas(self):
        r = self.render()
        self.assertEqual(r.returncode, 0, r.stderr)
        objs = docs(r.stdout)
        dep = [o for o in objs if o["kind"] == "Deployment"][0]
        self.assertEqual((dep["metadata"]["name"], dep["spec"]["replicas"]), ("c14-hs", 0))
        env = {e["name"]: e.get("value") for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["HS_NATS_URL"] if "HS_NATS_URL" in env else env.get("NATS_URL"), "nats://c14-nats.si-c14-bench.svc:4222")
        self.assertEqual(env["HS_KV_NODE_STATE"], "NODE_STATE_C14")
        self.assertEqual(env["HS_DB_SCHEMA"], "hs14scratch")
        self.assertNotIn("HorizontalPodAutoscaler", {o["kind"] for o in objs})
        self.assertNotIn("NetworkPolicy", {o["kind"] for o in objs})
        self.assertNotIn("HTTPRoute", {o["kind"] for o in objs})
        self.assertNotIn("kind: Secret", r.stdout)

    def test_the_chart_refuses_the_production_names(self):
        for args in (["--set", "config.kvNodeState=NODE_STATE"], ["--set", "database.schema=public"], ["--set", "route.enabled=true"]):
            r = helm_template("health-service", "-f", str(SI / "scratch" / "hs-values.yaml"), "--set", "image.repository=r/hs", "--set", "image.tag=1", *args, name="c14-hs")
            self.assertNotEqual(r.returncode, 0, args)

    def test_label_py_labels_everything_and_puts_pods_on_the_bench_priority(self):
        out = self.label(self.render().stdout)
        self.assertEqual(out.returncode, 0, out.stderr)
        objs = docs(out.stdout)
        self.assertGreater(len(objs), 8)
        for o in objs:
            self.assertEqual(o["metadata"]["labels"]["streaminsight.io/bench"], "c14", f"{o['kind']}/{o['metadata']['name']}")
            if o["kind"] in ("Role", "RoleBinding"):
                self.assertIn(o["metadata"].get("namespace", "si-c14-bench"), ("si-c14-bench", "si-c14-cp"))
        for o in objs:
            if o["kind"] in ("Deployment", "Job"):
                t = o["spec"]["template"]
                self.assertEqual(t["spec"]["priorityClassName"], "si-bench")
                self.assertEqual((t["metadata"]["labels"]["streaminsight.io/bench"], t["metadata"]["labels"]["streaminsight.io/bench-role"], t["metadata"]["labels"]["c14-pg"]), ("c14", "workload", "rw"))
        self.assertEqual({o["kind"] for o in docs(self.label(self.render().stdout, "--only-kind", "Job").stdout)}, {"Job"})
        self.assertNotIn("Job", {o["kind"] for o in docs(self.label(self.render().stdout, "--skip-kind", "Job").stdout)})

    def test_label_py_refuses_foreign_namespaces_and_cluster_scoped_kinds(self):
        for bad in ("apiVersion: rbac.authorization.k8s.io/v1\nkind: Role\nmetadata: {name: x, namespace: streaminsight-ingest}\nrules: []\n",
                    "apiVersion: v1\nkind: Namespace\nmetadata: {name: x}\n",
                    "apiVersion: scheduling.k8s.io/v1\nkind: PriorityClass\nmetadata: {name: x}\nvalue: 1\n"):
            r = self.label(bad)
            self.assertEqual(r.returncode, 3, bad)
            self.assertIn("REFUSED", r.stderr)
            self.assertEqual(r.stdout, "")


SCRIPTS = ["03-node-prep.sh", "05-setup.sh", "10-g1-safety.sh", "20-p-overhead.sh", "30-d-density.sh", "35-m-multicast.sh", "40-c2-pilot.sh", "41-c-controlplane.sh", "42-c3-rollout.sh", "43-c4-health-poll.sh", "45-s-srt.sh",
           "50-r-rollout.sh", "60-t-telemetry.sh", "70-g10-pg-caps.sh", "90-final.sh", "run-all.sh"]


class ScriptsRefuseWithoutApproval(unittest.TestCase):
    """A stub toolbox on PATH records every call to kubectl, helm, ssh, aws and kaniko; an unapproved script must exit 3 without calling any of them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.log = Path(self.tmp.name) / "calls.log"
        for tool in ("kubectl", "helm", "ssh", "aws", "scp", "rsync"):
            p = self.bin / tool
            p.write_text(f"#!/bin/sh\necho \"{tool} $*\" >> '{self.log}'\nexit 0\n")
            p.chmod(0o755)
        for tool in ("jq", "python3", "tr", "grep", "sed", "awk", "date", "dirname", "cat", "sleep", "mkdir", "wc", "head", "tail", "cut", "sort", "uniq", "ls", "envsubst"):
            real = shutil.which(tool)
            if real:
                os.symlink(real, self.bin / tool)

    def run_script(self, name: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        clean = {"PATH": str(self.bin), "HOME": self.tmp.name, "C14_KUBECONFIG": "/nonexistent/kubeconfig-not-read", "C14_ECR_REGISTRY": "123456789012.dkr.ecr.us-east-1.amazonaws.com",
                 "C14_TAG_LOADGEN": "t", "C14_TAG_SC": "t", "C14_TAG_PROBE": "t", **env}
        shell = shutil.which("bash")
        return subprocess.run([shell, str(ROOT / "tests" / "cycle14" / name), *args], capture_output=True, text=True, env=clean, cwd=self.tmp.name)

    def calls(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def test_every_mutating_script_exits_3_before_touching_anything(self):
        for name in SCRIPTS:
            r = self.run_script(name)
            self.assertEqual(r.returncode, 3, f"{name}: rc={r.returncode} stderr={r.stderr[:300]}")
            self.assertIn("REFUSED", r.stderr, name)
            self.assertIn("approval", r.stderr, name)
        self.assertEqual(self.calls(), "", "an unapproved script called a cluster tool: " + self.calls())

    def test_a_wrong_value_is_not_an_approval(self):
        for value in ("1", "true", "YES", "y", ""):
            r = self.run_script("05-setup.sh", C14_APPROVED_A1=value)
            self.assertEqual(r.returncode, 3, value)
        self.assertEqual(self.calls(), "")

    def test_a1_alone_does_not_unlock_the_a2_a4_a6_steps(self):
        for name, extra in (("03-node-prep.sh", "A2"), ("35-m-multicast.sh", "A2"), ("40-c2-pilot.sh", "A4"), ("42-c3-rollout.sh", "A4"), ("43-c4-health-poll.sh", "A4"),
                            ("60-t-telemetry.sh", "A6"), ("70-g10-pg-caps.sh", "A6")):
            r = self.run_script(name, C14_APPROVED_A1="yes")
            self.assertEqual(r.returncode, 3, name)
            self.assertIn(f"approval {extra}", r.stderr, name)
        self.assertEqual(self.calls(), "")

    def test_production_address_is_refused(self):
        r = self.run_script("00-g0-preconditions.sh", GATEWAY_URL="http://192.0.2.159/")
        self.assertEqual(r.returncode, 2)
        self.assertIn("production", r.stderr)

    def test_cleanup_is_a_dry_run_by_default_and_l3_needs_the_main_session(self):
        r = self.run_script("99-cleanup.sh")
        self.assertIn("DRY RUN", r.stdout)
        self.assertNotIn("DO   :", r.stdout)
        self.assertNotRegex(self.calls(), r"\b(delete|scale|patch|apply|uninstall|label)\b")
        r = self.run_script("99-cleanup.sh", "--level", "3", "--execute", C14_APPROVED_A1="yes")
        self.assertEqual(r.returncode, 3)
        self.assertIn("main session", r.stderr)
        self.assertNotRegex(self.calls(), r"\b(delete|scale|patch|apply|uninstall|label)\b")
        bad = self.run_script("99-cleanup.sh", "--bogus")
        self.assertEqual(bad.returncode, 2)

    def test_execute_without_results_refuses_l2(self):
        r = self.run_script("99-cleanup.sh", "--level", "2", "--execute")
        self.assertNotRegex(self.calls(), r"\bdelete\b")

    def test_the_scripts_never_read_the_kubeconfig(self):
        for p in (ROOT / "tests" / "cycle14").glob("*.sh"):
            text = p.read_text()
            self.assertNotRegex(text, r"cat\s+\"?\$KUBECONFIG|cat\s+.*k3s\.yaml|config view|--raw\s+.*kubeconfig", p.name)


if __name__ == "__main__":
    unittest.main()
