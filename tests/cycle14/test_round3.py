"""Cycle 14 coder round 3: tests for the code tester's defects D5-D11 that need helm / bash / PyYAML only (D1-D4 and D8 have unit tests in services/*/tests and
test_tester_review.py). No cluster, no network, no credential."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CY = ROOT / "tests" / "cycle14"
SI = ROOT / "deploy" / "si-loadgen"
HELM = shutil.which("helm")
BASE = ["--set", "images.loadgen=r/l:1", "--set", "images.sourceController=r/s:1", "--set", "images.probe=r/p:1"]


def docs(text: str) -> list[dict]:
    import yaml
    return [d for d in yaml.safe_load_all(text) if d]


@unittest.skipUnless(HELM, "helm is required")
class NodeProbeManifest(unittest.TestCase):
    """D7: no hostPath of the host root, no SYS_PTRACE; hostPID for /proc, hostNetwork for the host's UDP counters."""

    def setUp(self):
        r = subprocess.run([HELM, "template", "t", str(SI), "-n", "si-c14-bench", *BASE], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.objs = docs(r.stdout)
        self.ds = next(o for o in self.objs if o["kind"] == "DaemonSet" and o["metadata"]["name"] == "c14-nodeprobe")

    def test_mounts_only_the_cgroup_tree_and_the_datastore_directory(self):
        spec = self.ds["spec"]["template"]["spec"]
        paths = {v["hostPath"]["path"] for v in spec["volumes"] if "hostPath" in v}
        self.assertNotIn("/", paths)
        self.assertEqual(paths, {"/sys/fs/cgroup", "/var/lib/rancher/k3s/server/db"})
        for v in spec["volumes"]:
            if "hostPath" in v:
                mount = next(m for m in spec["containers"][0]["volumeMounts"] if m["name"] == v["name"])
                self.assertTrue(mount["readOnly"], v["name"])
        env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
        self.assertEqual(env["C14_ROOTFS"], "/host/db")                           # root filesystem free space is read from the mounted datastore directory

    def test_no_ptrace_no_privilege_hostpid_and_hostnetwork(self):
        spec = self.ds["spec"]["template"]["spec"]
        sc = spec["containers"][0]["securityContext"]
        self.assertEqual(sc["capabilities"], {"drop": ["ALL"]})
        self.assertIs(sc["allowPrivilegeEscalation"], False)
        self.assertIs(sc["readOnlyRootFilesystem"], True)
        self.assertNotIn("privileged", sc)
        self.assertTrue(spec["hostPID"])
        self.assertTrue(spec["hostNetwork"])
        self.assertEqual(spec["dnsPolicy"], "ClusterFirstWithHostNet")
        self.assertNotIn("SYS_PTRACE", str(self.ds))


@unittest.skipUnless(HELM, "helm is required")
class GuardManifest(unittest.TestCase):
    def test_guard_can_read_postgres_metrics_and_gets_the_bench_nats_limit(self):
        r = subprocess.run([HELM, "template", "t", str(SI), "-n", "si-c14-bench", *BASE], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        dep = next(o for o in docs(r.stdout) if o["kind"] == "Deployment" and o["metadata"]["name"] == "c14-guard")
        labels = dep["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels["c14-pg"], "ro")                                    # NetworkPolicy c14-egress-data: 5432 / 9187 of streaminsight-data
        self.assertEqual(labels["c14-shared-nats"], "ro")
        env = {e["name"]: e.get("value") for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["C14_NATS_STORE_BYTES"], "4Gi")
        self.assertEqual(env["C14_PG_NS"], "streaminsight-data")

    def test_reaper_may_delete_cronjobs(self):
        r = subprocess.run([HELM, "template", "t", str(SI), "-n", "si-c14-bench", *BASE], capture_output=True, text=True)
        roles = [o for o in docs(r.stdout) if o["kind"] == "Role" and o["metadata"]["name"] == "c14-reaper"]
        self.assertTrue(roles)
        for role in roles:
            self.assertTrue(any("cronjobs" in rule["resources"] and "delete" in rule["verbs"] for rule in role["rules"]))


@unittest.skipUnless(HELM, "helm is required")
class ScratchReleasesAreBenchLabelledEndToEnd(unittest.TestCase):
    """D5: the scratch alarm / metrics releases of G10 and stage T go through scratch/label.py (like c14-hs), so every object is labelled and L1/L2 find it."""

    def render(self, chart: str, *args: str) -> str:
        r = subprocess.run([HELM, "template", f"c14-{chart}", str(ROOT / "deploy" / f"{chart}-service"), "-n", "si-c14-bench", "--set", "image.repository=r/x", "--set", "image.tag=1",
                            "--set", f"database.schema=c14bench_{chart}", "--set", f"database.secretName=c14-{chart}-db", "--set", "autoscaling.enabled=false", "--set", "api.replicaCount=1",
                            "--set", "route.enabled=false", "--set", "api.podDisruptionBudget.enabled=false", "--set", "config.legacyUrl=", *args], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def label(self, text: str) -> list[dict]:
        r = subprocess.run([sys.executable, str(SI / "scratch" / "label.py")], input=text, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return docs(r.stdout)

    def check(self, objs: list[dict]) -> None:
        self.assertTrue(objs)
        kinds = {o["kind"] for o in objs}
        self.assertIn("Deployment", kinds)
        self.assertIn("Job", kinds)
        for o in objs:
            name = f"{o['kind']}/{o['metadata']['name']}"
            self.assertEqual(o["metadata"]["namespace"], "si-c14-bench", name)
            self.assertEqual(o["metadata"]["labels"]["streaminsight.io/bench"], "c14", name)
            if o["kind"] in ("Deployment", "Job"):
                tpl = o["spec"]["template"]
                self.assertEqual(o["metadata"]["labels"]["streaminsight.io/bench-role"], "workload", name)       # teardown L1 lists by this label
                self.assertEqual(tpl["metadata"]["labels"]["streaminsight.io/bench"], "c14", name)
                self.assertEqual(tpl["metadata"]["labels"]["streaminsight.io/bench-role"], "workload", name)
                self.assertEqual(tpl["metadata"]["labels"]["c14-pg"], "rw", name)                                # the migrate Job reaches PostgreSQL under the NetworkPolicy
                self.assertEqual(tpl["spec"]["priorityClassName"], "si-bench", name)

    def test_alarm_release(self):
        self.check(self.label(self.render("alarm", "--set", "config.natsUrl=nats://c14-nats.si-c14-bench.svc:4222")))

    def test_metrics_release_with_its_cronjobs(self):
        extra = ["--set", "config.probeUrl=", "--set", "config.natsUrl=nats://c14-nats.si-c14-bench.svc:4222"]
        objs = self.label(self.render("metrics", *extra))
        self.check(objs)
        crons = self.label(self.render("metrics", *extra, "--set", "rollup.enabled=true", "--set", "partitions.enabled=true"))      # G10 may leave the CronJobs on
        cj = [o for o in crons if o["kind"] == "CronJob"]
        self.assertTrue(cj)
        for o in cj:
            self.assertEqual(o["metadata"]["labels"]["streaminsight.io/bench-role"], "workload")
            tpl = o["spec"]["jobTemplate"]["spec"]["template"]
            self.assertEqual(tpl["metadata"]["labels"]["streaminsight.io/bench"], "c14")
            self.assertEqual(tpl["spec"]["priorityClassName"], "si-bench")

    def test_the_scripts_use_scratch_release_and_never_helm_install_the_scratch_services(self):
        for name in ("60-t-telemetry.sh", "70-g10-pg-caps.sh"):
            text = (CY / name).read_text()
            self.assertIn("scratch_release", text, name)
            self.assertNotRegex(text, r"helm[^\n]*upgrade --install c14-(alarm|metrics)", name)
            self.assertNotIn("KB label pods", text, name)          # the post-hoc pod labelling of round 2 is gone: nothing is labelled after the fact
        self.assertIn("natsUrl=$NATS", (CY / "70-g10-pg-caps.sh").read_text().replace("config.natsUrl=", "natsUrl="))      # never the shared NATS default


class G10Script(unittest.TestCase):
    """D9: the script produces g10.json from pgcaps figures (no 'not built' note, no hand-filled file)."""

    def test_no_stale_note_and_the_figures_file_is_produced(self):
        text = (CY / "70-g10-pg-caps.sh").read_text()
        self.assertNotIn("not built", text)
        self.assertNotIn("then fill", text)
        self.assertIn("python -m si_loadgen pgcaps", text)
        self.assertIn('figures.py" G10', text)
        self.assertIn('> "$LOCAL/g10.json"', text)
        self.assertIn("C14_PG_MONITOR_SECRET", text)

    def test_g10_figures_from_pgcaps_and_the_writer_histogram(self):
        sys.path.insert(0, str(CY))
        import figures
        rel = {"cap": 3, "peak_per_pod": 3, "requests": 1000, "concurrency": 40, "hung": 0, "max_503_s": 5.1, "pool_timeout_s": 5.0, "count_503": 10, "idle_returns_to_min": True}
        rows = [{"ts": 100.0, "kind": "scrape", "name": "metricswriter", "data": [["metrics_writer_lag_seconds_bucket", {"le": "1"}, 10.0], ["metrics_writer_lag_seconds_bucket", {"le": "+Inf"}, 10.0]]},
                {"ts": 900.0, "kind": "scrape", "name": "metricswriter", "data": [["metrics_writer_lag_seconds_bucket", {"le": "1"}, 510.0], ["metrics_writer_lag_seconds_bucket", {"le": "+Inf"}, 510.0]]}]
        out = figures.g10(rows, {"releases": {"alarm-service": rel, "metrics-service": rel}, "server_total_peak": 40, "window": [150.0, 950.0]})
        self.assertEqual(out["server_total_peak"], 40)
        self.assertEqual(out["writer_lag_during_burst_s"], 1.0)
        self.assertEqual(set(out["releases"]), {"alarm-service", "metrics-service"})
        import gates
        results = gates.g10_pg_caps(out)
        self.assertTrue(all(ok for ok, _ in results), results)
        self.assertEqual(figures.g10([], {}), {})                                     # nothing measured: nothing invented (the gate then FAILs "not measured")


class CleanupAndFinal(unittest.TestCase):
    """D10: L2 checks A6 before it deletes anything; the primary is resolved, not hard-coded; the final queries are read-only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.log = Path(self.tmp.name) / "calls.log"
        for tool in ("kubectl", "helm", "ssh", "aws"):
            p = self.bin / tool
            p.write_text(f"#!/bin/sh\necho \"{tool} $*\" >> '{self.log}'\nexit 0\n")
            p.chmod(0o755)
        for tool in ("jq", "python3", "tr", "grep", "sed", "awk", "date", "dirname", "cat", "sleep", "mkdir", "wc", "head", "tail", "cut", "sort", "uniq", "ls", "envsubst", "env"):
            real = shutil.which(tool)
            if real:
                os.symlink(real, self.bin / tool)

    def run_cleanup(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        e = {"PATH": str(self.bin), "HOME": self.tmp.name, "C14_KUBECONFIG": "/nonexistent/kubeconfig-not-read", **env}
        return subprocess.run([shutil.which("bash"), str(CY / "99-cleanup.sh"), *args], capture_output=True, text=True, env=e, cwd=self.tmp.name)

    def test_l2_execute_without_a6_refuses_before_deleting_anything(self):
        r = self.run_cleanup("--level", "2", "--execute")
        self.assertEqual(r.returncode, 3, r.stderr + r.stdout)
        self.assertIn("A6", r.stderr)
        self.assertNotIn(" delete ", self.log.read_text() if self.log.exists() else "", "something was deleted before the A6 check")

    def test_the_dry_run_needs_no_approval_and_changes_nothing(self):
        r = self.run_cleanup("--level", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotRegex(self.log.read_text() if self.log.exists() else "", r"\b(delete|scale|patch|apply|uninstall)\b")

    def test_no_script_hard_codes_the_pg_pod_and_the_final_queries_are_read_only(self):
        for f in sorted(CY.glob("*.sh")):
            text = f.read_text()
            code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#") and "never a hard-coded" not in l)
            self.assertNotIn("si-pg-1", code, f.name)
        final = (CY / "90-final.sh").read_text()
        self.assertIn("pg_ro", final)
        self.assertNotRegex(final, r"psql -U postgres")
        common = (CY / "common.sh").read_text()
        self.assertIn("default_transaction_read_only=on", common)
        self.assertIn("cnpg.io/instanceRole=primary", common)


class QuotaAndAdmission(unittest.TestCase):
    def test_setup_quota_counts_the_infra_pods(self):
        text = (CY / "05-setup.sh").read_text()
        self.assertRegex(text, r'POD_Q=\$\(\(H \+ 7\)\)')   # 6 infra pods + 1 slot for the reaper CronJob (05-setup.sh comment)
        self.assertIn("quota_pods=$POD_Q", text)


if __name__ == "__main__":
    unittest.main()
