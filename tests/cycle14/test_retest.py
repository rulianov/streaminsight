"""Cycle 14 code-tester RE-TEST (after coder round 3): tests that pin the NEW defects N1-N6 found in round 3. They are `expectedFailure` while the defect exists (the run stays green
and the defect is documented); when the coder fixes one, the test starts passing and unittest reports an UNEXPECTED SUCCESS: remove the decorator then. No cluster, no network."""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CY = ROOT / "tests" / "cycle14"
sys.path.insert(0, str(ROOT / "services" / "si-loadgen" / "src"))

from si_loadgen import guard as G                      # noqa: E402
from si_loadgen.thresholds import DEFAULT_RULES, Guard  # noqa: E402

HEALTHY = {"node_cpu_busy_pct": 10, "softirq_max_cpu_pct": 1, "psi_cpu_some_avg10": 0, "mem_available_gib": 50, "psi_mem_full_avg10": 0, "rootfs_free_gb": 100, "rootfs_free_pct": 60,
           "pods_nonterminal": 100, "real_pod_incidents": 0, "real_sources_bad": 0, "udp_errors_over_baseline": 0, "pg_backends": 20, "shared_nats_growth_mib": 0,
           "shared_nats_reserved_mib": 100, "bench_nats_pct": 1, "api_mutating_p99_s": 0.1, "api_errors_60s": 0, "api_list_p99_s": 0.1, "k3s_cpu_cores": 1, "kine_growth_gib": 0,
           "readyz_failures_30s": 0, "nodeprobe_age_s": 1}


class FailClosedStillHolds(unittest.TestCase):
    """D2 as fixed: every critical metric that is absent for more than 30 s is a HOLD (passes; regression guard)."""

    def test_every_critical_rule_holds_when_its_metric_is_absent(self):
        for rule in DEFAULT_RULES:
            if not rule.critical:
                continue
            c = [0.0]
            g = Guard(clock=lambda: c[0])
            sample = {k: v for k, v in HEALTHY.items() if k != rule.metric}
            g.evaluate(sample)
            c[0] = 29
            self.assertEqual(g.evaluate(sample).state, "run", rule.name)
            c[0] = 31
            self.assertEqual(g.evaluate(sample).state, "hold", rule.name)


class N1UdpDoubleCount(unittest.TestCase):
    def test_a_bench_socket_drop_is_not_over_baseline(self):
        """N1: the kernel charges ONE receive-buffer drop to both RcvbufErrors and InErrors (udp.c: 'an ENOMEM error is charged twice') and to the socket's own `drops` column once.
        The monitor sums RcvbufErrors + InErrors and subtracts the bench sockets' drops once, so every bench drop leaves +1 'over baseline' and the rule (ABORT at > 0) trips."""
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        base = {"udp_rcvbuf_errors": 100, "udp_in_errors": 100, "udp_bench_drops_total": 0}
        self.assertEqual(m.observe(0.0, base), 0.0)
        after = {"udp_rcvbuf_errors": 150, "udp_in_errors": 150, "udp_bench_drops_total": 50}      # 50 drops, all on bench sockets, charged twice in the node counters
        self.assertEqual(m.observe(30.0, after), 0.0)


    def test_bench_socket_close_within_5s_of_last_drops_is_not_an_abort(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0.0, {"udp_rcvbuf_errors": 100, "udp_in_errors": 100, "udp_bench_drops_total": 0})
        self.assertEqual(m.observe(5.0, {"udp_rcvbuf_errors": 150, "udp_in_errors": 150, "udp_bench_drops_total": 50}), 0.0)
        # the socket closes: its 50 drops leave the bench total, and 10 final drops (x2) never reached it
        self.assertEqual(m.observe(10.0, {"udp_rcvbuf_errors": 160, "udp_in_errors": 160, "udp_bench_drops_total": 0}), 0.0)
        self.assertEqual(m.observe(15.0, {"udp_rcvbuf_errors": 160, "udp_in_errors": 160, "udp_bench_drops_total": 0}), 0.0)

    def test_real_non_bench_drops_are_still_detected(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0.0, {"udp_rcvbuf_errors": 100, "udp_in_errors": 100, "udp_bench_drops_total": 0})
        self.assertEqual(m.observe(30.0, {"udp_rcvbuf_errors": 150, "udp_in_errors": 150, "udp_bench_drops_total": 20}), 60.0)      # 30 foreign drops, charged twice
        self.assertGreater(m.observe(40.0, {"udp_rcvbuf_errors": 150, "udp_in_errors": 155, "udp_bench_drops_total": 20}), 0.0)    # an InErrors-only (checksum) error


class N2RealSourceBaseline(unittest.TestCase):
    def test_an_empty_first_observation_must_not_freeze_an_empty_baseline(self):
        """N2: guard.run() swallows every KV read error and still reports real_sources_bad = 0 (measured), and the watcher then takes `running0 = {}` from that first, empty
        observation for the rest of the run: a real source that stops later is never counted."""
        w = G.RealSourceWatcher()
        self.assertEqual(w.observe({}), 0)                                                  # the KV read failed at start: no states
        live = {"a": {"status": "running", "metrics": {}}}
        w.observe(live)
        self.assertEqual(w.observe({"a": {"status": "stopped", "metrics": {}}}), 1)


    def test_baseline_is_set_only_from_a_nonempty_read_and_a_blank_legacy_doc_is_no_baseline(self):
        w = G.RealSourceWatcher()
        w.observe({}, {"streams": []})
        self.assertIsNone(w.legacy_live)
        self.assertEqual(w.legacy({"streams": [{"id": "x", "status": "running"}]}), 0)
        self.assertEqual(w.legacy({"streams": [{"id": "x", "status": "stopped"}]}), 1)

    def test_run_returns_none_when_no_bucket_was_read(self):
        src = (ROOT / "services" / "si-loadgen" / "src" / "si_loadgen" / "guard.py").read_text()
        self.assertIn("if read_ok == 0 or not states", src)
        self.assertIn('state["legacy"] = None', src)


class N3NonFinite(unittest.TestCase):
    def test_a_nan_measure_is_unmeasured_not_a_pass(self):
        """N3 (low): float('nan') compares false with every limit, so a critical rule fed NaN (a Prometheus 'NaN' sample, a 0/0 in a producer) passes silently."""
        c = [0.0]
        g = Guard(clock=lambda: c[0])
        sample = dict(HEALTHY, pg_backends=math.nan)
        g.evaluate(sample)
        c[0] = 31
        self.assertEqual(g.evaluate(sample).state, "hold")

    def test_inf_is_unmeasured_too(self):
        c = [0.0]
        g = Guard(clock=lambda: c[0])
        sample = dict(HEALTHY, api_errors_60s=math.inf)
        g.evaluate(sample)
        c[0] = 31
        self.assertEqual(g.evaluate(sample).state, "hold")


class N4CleanupL2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.log = Path(self.tmp.name) / "calls.log"
        # the primary is found, every `exec` (the read-only schema query AND the DROP) fails, as when the pod is not reachable
        (self.bin / "kubectl").write_text(f"""#!/bin/sh
echo "kubectl $*" >> '{self.log}'
case "$*" in
  *exec*) exit 1;;
  *instanceRole=primary*) printf 'si-pg-2';;
esac
exit 0
""")
        (self.bin / "kubectl").chmod(0o755)
        for tool in ("helm", "ssh", "aws"):
            (self.bin / tool).write_text(f"#!/bin/sh\necho \"{tool} $*\" >> '{self.log}'\nexit 0\n")
            (self.bin / tool).chmod(0o755)
        for tool in ("jq", "python3", "tr", "grep", "sed", "awk", "date", "dirname", "cat", "sleep", "mkdir", "wc", "head", "tail", "cut", "sort", "uniq", "ls", "envsubst", "env"):
            real = shutil.which(tool)
            if real:
                os.symlink(real, self.bin / tool)

    def test_l2_without_a6_does_not_run_a_drop_schema_even_when_the_schema_query_failed(self):
        """N4: `schemas_present` swallows a failing query (empty = 'none'), so L2 --execute without A6 passes the gate, and the DROP SCHEMA loop that follows no longer has its own
        `approve A6` (round 3 removed it): the drop is attempted on the shared PostgreSQL without approval."""
        e = {"PATH": str(self.bin), "HOME": self.tmp.name, "C14_KUBECONFIG": "/nonexistent/kubeconfig-not-read", "C14_NO_RESULTS": "yes"}
        r = subprocess.run([shutil.which("bash"), str(CY / "99-cleanup.sh"), "--level", "2", "--execute"], capture_output=True, text=True, env=e, cwd=self.tmp.name)
        calls = self.log.read_text() if self.log.exists() else ""
        self.assertNotIn("DROP SCHEMA", calls, r.stdout + r.stderr)


class N5G10HasNoWriterFeed(unittest.TestCase):
    def test_the_g10_script_feeds_the_scratch_writer(self):
        """N5: G10 requires writer lag during the burst, read from `metrics_writer_lag_seconds` of the scratch writer. The histogram only moves when telemetry arrives; 70-g10 starts no
        synth, so the figure is None and the gate FAILs 'not measured' on every run (or the writer path is never exercised)."""
        self.assertIn("synth", (CY / "70-g10-pg-caps.sh").read_text())


if __name__ == "__main__":
    unittest.main()
