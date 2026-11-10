"""Cycle 14 code-tester review: regression tests for the harness fixes, and `expectedFailure` tests that pin the DEFECTS reported to the coder (they flip to "unexpected success"
when the coder fixes them: then delete the decorator). No cluster, no network."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CY = ROOT / "tests" / "cycle14"
SRC = ROOT / "services" / "si-loadgen" / "src"
sys.path.insert(0, str(SRC))


class HarnessFixes(unittest.TestCase):
    def test_common_sh_refuses_a_namespace_that_is_not_a_bench_namespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.log"
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            for tool in ("kubectl", "helm", "ssh", "aws"):
                (bindir / tool).write_text(f"#!/bin/sh\necho {tool} >> '{log}'\nexit 0\n")
                (bindir / tool).chmod(0o755)
            for tool in ("jq", "dirname", "mkdir"):
                if shutil.which(tool):
                    (bindir / tool).symlink_to(shutil.which(tool))
            for var in ("C14_NS_BENCH", "C14_NS_CP"):
                r = subprocess.run([shutil.which("bash"), str(CY / "00-g0-preconditions.sh")], capture_output=True, text=True, cwd=tmp,
                                   env={"PATH": str(bindir), "HOME": tmp, var: "streaminsight-ingest"})
                self.assertEqual(r.returncode, 2, var)
                self.assertIn("not a si-c14-* bench namespace", r.stderr)
            self.assertFalse(log.exists(), "a tool was called")

    def test_run_stage_does_not_pass_a_job_name_together_with_a_selector(self):
        """kubectl: 'name cannot be provided when a selector is specified' (the old line failed silently and a re-run of a stage could not start)."""
        text = (CY / "common.sh").read_text()
        self.assertNotRegex(text, r'delete job "c14-driver-\$lc" -l')
        self.assertIn('--field-selector "metadata.name=c14-driver-$lc"', text)

    def test_g1_net_test_pod_is_on_the_bench_priority_class(self):
        self.assertIn('"priorityClassName":"si-bench"', (CY / "10-g1-safety.sh").read_text())

    def test_label_py_gives_every_namespaced_object_an_explicit_bench_namespace(self):
        label = ROOT / "deploy" / "si-loadgen" / "scratch" / "label.py"
        for kind, extra in (("Service", ""), ("Role", "rules: []\n"), ("ConfigMap", "")):
            doc = f"apiVersion: v1\nkind: {kind}\nmetadata: {{name: x}}\n{extra}"
            r = subprocess.run([sys.executable, str(label)], input=doc, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("namespace: si-c14-bench", r.stdout)
        r = subprocess.run([sys.executable, str(label)], input="apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: x}\nrules: []\n", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("namespace:", r.stdout)

    def test_script_43_applies_without_dash_n_because_the_file_has_two_namespaces(self):
        text = (CY / "43-c4-health-poll.sh").read_text()
        self.assertNotIn('KB apply -f "$LOCAL/hs-', text)

    def test_90_final_never_writes_a_zero_for_a_figure_it_did_not_measure(self):
        text = (CY / "90-final.sh").read_text()
        self.assertNotIn("mem_available_delta_gib:0", text)
        self.assertNotIn("rootfs_delta_gb:0", text)
        self.assertNotIn("l3_left:[]", text)


class ReportedDefects(unittest.TestCase):
    """Each test states the DESIGN; it currently fails; see the tester report."""

    @unittest.expectedFailure
    def test_D1_pod_thresholds_are_inclusive_222_hold_228_abort(self):
        from si_loadgen.thresholds import Guard
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"pods_nonterminal": 222}).state, "hold")        # design 7: ">= 222"
        self.assertEqual(Guard(clock=lambda: 0.0).evaluate({"pods_nonterminal": 228}).state, "abort")       # design 7: ">= 228"

    @unittest.expectedFailure
    def test_D2_every_guard_rule_has_a_producer(self):
        """pg_backends, bench_nats_pct and udp_errors_over_baseline are never put into the guard sample: three rules of design 7 never evaluate (silently 'unmeasured')."""
        from si_loadgen.thresholds import DEFAULT_RULES
        producers = "".join((SRC / "si_loadgen" / n).read_text() for n in ("guard.py", "nodeprobe.py", "collect.py"))
        missing = [r.metric for r in DEFAULT_RULES if not re.search(r'["\']' + re.escape(r.metric) + r'["\']', producers)]
        self.assertEqual(missing, [])

    @unittest.expectedFailure
    def test_D3_a_guard_that_never_hears_the_node_probe_is_not_blind(self):
        """nodeprobe_age_s is 0.0 while no node sample has ever arrived, so the 'guard is blind' rule (20 s / 60 s) can never fire at start-up."""
        text = (SRC / "si_loadgen" / "guard.py").read_text()
        self.assertNotRegex(text, r'time\.time\(\) - latest\["at"\] if latest\["at"\] else 0\.0')


if __name__ == "__main__":
    unittest.main()
