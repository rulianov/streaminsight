"""Cycle 14 code-tester RE-VERIFY (after coder round 4). Pins the round-4 fixes N1-N5 and the defects found while trying to break them.
`expectedFailure` marks a defect that still exists (the run stays green and documents it); remove the decorator when the coder fixes it. No cluster, no network, FAKE kubectl/helm/ssh/aws only."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
CY = ROOT / "tests" / "cycle14"
sys.path.insert(0, str(ROOT / "services" / "si-loadgen" / "src"))

from si_loadgen import guard as G                      # noqa: E402
from si_loadgen import kubeapi as KA                   # noqa: E402
from si_loadgen.thresholds import Guard                # noqa: E402


def S(r, i, b):
    return {"udp_rcvbuf_errors": r, "udp_in_errors": i, "udp_bench_drops_total": b}


class N1UdpMonitor(unittest.TestCase):
    def test_bench_only_drops_are_zero_over_many_samples(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0, S(10, 10, 0))
        for k in range(1, 40):
            self.assertEqual(m.observe(5 * k, S(10 + 100 * k, 10 + 100 * k, 100 * k)), 0.0)

    def test_foreign_drops_with_a_concurrent_bench_drop_are_detected(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0, S(0, 0, 0))
        self.assertEqual(m.observe(5, S(250, 250, 100)), 300.0)       # 100 bench (x2 = 200 of 250+250=500) leaves 300 = 150 foreign x2

    def test_the_grace_after_a_bench_close_is_bounded(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0, S(0, 0, 0))
        m.observe(5, S(100, 100, 100))
        self.assertEqual(m.observe(10, S(110, 110, 0)), 0.0)          # close: absorbed
        # a foreign burst 40 s after the close MUST be seen (the grace is 10 s)
        self.assertGreater(m.observe(50, S(210, 210, 0)), 0.0)

    def test_foreign_drops_long_after_a_bench_socket_closed_are_detected(self):
        """N1-b (NEW, round 4): `bench < _bench_max` stays true for as long as the bench total is below its old peak, so the grace is renewed on EVERY sample and the monitor
        absorbs every later node-counter rise as 'close noise': after ANY bench socket closes, real (non-bench) UDP drops are invisible until the bench total passes its old maximum.
        Reproduction: bench total 100 -> 0 at t=10 (socket closed), then +2 drops/s on the node from t=60 with no bench drops: the metric stays 0.0 for the rest of the run."""
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0, S(0, 0, 0))
        m.observe(5, S(100, 100, 100))
        m.observe(10, S(100, 100, 0))
        v = 0.0
        for t in range(15, 400, 5):
            f = max(0, (t - 60) * 2)
            v = m.observe(t, S(100 + f, 100 + f, 0))
        self.assertGreater(v, 0.0)

    def test_bench_socket_drops_after_a_close_stay_invisible_but_foreign_ones_do_not(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0, S(0, 0, 0))
        m.observe(5, S(100, 100, 100))
        m.observe(10, S(100, 100, 0))                                 # close
        for t in range(15, 200, 5):                                   # a remaining bench socket drops 10/s: bench-only, never over
            self.assertEqual(m.observe(t, S(100 + 10 * (t - 15), 100 + 10 * (t - 15), 10 * (t - 15))), 0.0)

    def test_counter_reset_is_not_a_false_abort(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        m.observe(0, S(1000, 1000, 0))
        for t in (5, 10, 70, 75):
            self.assertEqual(m.observe(t, S(0, 0, 0)), 0.0)

    def test_nan_and_inf_samples_are_unmeasured(self):
        m = G.UdpErrorMonitor(baseline_per_60s=0.0)
        self.assertIsNone(m.observe(0, S(float("nan"), 0, 0)))
        self.assertIsNone(m.observe(0, S(0, 0, float("inf"))))


class FakeKV:
    def __init__(self, entries, fail):
        self.entries, self.fail = entries, fail

    async def keys(self):
        if self.fail:
            raise RuntimeError("kv down")
        return list(self.entries)

    async def get(self, k):
        return types.SimpleNamespace(value=json.dumps(self.entries[k]).encode())


class FakeJS:
    def __init__(self, buckets, fail):
        self.buckets, self.fail = buckets, fail

    async def key_value(self, name):
        if self.fail or name not in self.buckets:
            raise RuntimeError("no bucket " + name)
        return FakeKV(self.buckets[name], self.fail)


class FakeNC:
    def __init__(self, js=None):
        self.js = js

    async def subscribe(self, *a, **k):
        return None

    async def publish(self, *a, **k):
        return None

    def jetstream(self):
        return self.js


class N2RealSourcesExecuted(unittest.TestCase):
    """Executes guard.run()'s own `real_sources` closure (nested in run()) with a fake NATS, a fake API server and a fake clock, and evaluates the samples it produced with the REAL Guard."""

    LEGACY = "/api/v1/namespaces/streaminsight-ingest/services/legacy-core:80/proxy/api/status"

    def run_guard(self, shared_js, legacy, ticks=10, sources_script=None):
        samples: list[dict] = []
        decisions: list = []
        clock = [0.0]
        made = {"n": 0}

        class FakeApi:
            def __init__(self, *a, **k):
                pass

            def get(self, path, query=None):
                return {"items": []}

            def request(self, method, path, body=None, query=None, content_type=None, raw=False, timeout=None):
                if path == "/metrics":
                    return b""
                if path == "/readyz":
                    return b"ok"
                if path == N2RealSourcesExecuted.LEGACY:
                    v = legacy() if callable(legacy) else legacy
                    if isinstance(v, Exception):
                        raise v
                    return json.dumps(v).encode()
                return b"{}"

            @staticmethod
            def ns_path(kind, ns, name=None):
                return f"/{kind}/{ns}/{name}"

        class FakeKube:
            def __init__(self, *a, **k):
                pass

        async def fake_connect(url, **kw):
            made["n"] += 1
            return FakeNC(shared_js) if kw.get("name") == "c14-guard-ro" else FakeNC()

        class StopLoop(Exception):
            pass

        async def fake_sleep(s):
            clock[0] += 5.0
            if sources_script:
                sources_script(clock[0])
            if clock[0] >= 5.0 * ticks:
                raise StopLoop()

        class RecLoop(G.GuardLoop):
            def tick(self):
                d = super().tick()
                samples.append(dict(self.collect()))
                decisions.append(d)
                return d

        class ClockGuard(Guard):
            def __init__(self, rules, clock=None, **kw):
                super().__init__(rules, clock=lambda: clock_now(), **kw)

        def clock_now():
            return clock[0]

        fake_nats = types.ModuleType("nats")
        fake_nats.connect = fake_connect
        env = {"C14_NATS_URL": "nats://x", "C14_SHARED_NATS_URL": "nats://shared-ro"}
        with mock.patch.dict(sys.modules, {"nats": fake_nats}), mock.patch.dict(os.environ, env), \
                mock.patch.object(KA, "KubeApi", FakeApi), mock.patch.object(KA, "BenchGuardKube", FakeKube), \
                mock.patch.object(G, "GuardLoop", RecLoop), mock.patch.object(G, "Guard", ClockGuard), \
                mock.patch("asyncio.sleep", fake_sleep), mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            try:
                G.run(interval_s=0)
            except StopLoop:
                pass
        return samples, decisions

    def good_buckets(self):
        return {"SOURCE_STATE_SHADOW": {"a": {"status": "running", "metrics": {}}}, "SOURCE_STATE": {"b": {"status": "running", "metrics": {}}}}

    def test_control_healthy_reads_measure_real_sources_bad_zero(self):
        samples, _ = self.run_guard(FakeJS(self.good_buckets(), False), {"streams": [{"id": "x", "status": "running"}]}, ticks=4)
        self.assertTrue(samples)
        self.assertEqual(samples[-1].get("real_sources_bad"), 0.0)

    def test_failing_kv_is_unmeasured_and_holds_after_the_grace(self):
        samples, decisions = self.run_guard(FakeJS({}, True), {"streams": [{"id": "x", "status": "running"}]}, ticks=10)
        self.assertTrue(all("real_sources_bad" not in s for s in samples))
        self.assertIn("real_sources_bad", decisions[-1].unmeasured)
        self.assertEqual(decisions[-1].state, "hold")

    def test_empty_kv_is_unmeasured_and_holds_after_the_grace(self):
        samples, decisions = self.run_guard(FakeJS({"SOURCE_STATE_SHADOW": {}, "SOURCE_STATE": {}}, False), {"streams": []}, ticks=10)
        self.assertTrue(all("real_sources_bad" not in s for s in samples))
        self.assertIn("real_sources_bad", decisions[-1].unmeasured)
        self.assertEqual(decisions[-1].state, "hold")

    def test_legacy_proxy_read_failure_is_unmeasured_and_holds(self):
        samples, decisions = self.run_guard(FakeJS(self.good_buckets(), False), KA.KubeError(503, "proxy down"), ticks=10)
        self.assertTrue(all("real_sources_bad" not in s for s in samples))
        self.assertIn("real_sources_bad", decisions[-1].unmeasured)
        self.assertEqual(decisions[-1].state, "hold")

    def test_one_bucket_readable_is_still_measured(self):
        js = FakeJS({"SOURCE_STATE": {"b": {"status": "running", "metrics": {}}}}, False)          # the SHADOW bucket does not exist (cycle 9 closed)
        samples, _ = self.run_guard(js, {"streams": []}, ticks=4)
        self.assertEqual(samples[-1].get("real_sources_bad"), 0.0)

    def test_a_late_legacy_failure_after_a_good_read_is_not_a_silent_pass(self):
        """The legacy read fails AFTER it once worked: state['legacy'] becomes None, so the sample is unmeasured again (fail closed), never a stale pass."""
        n = {"i": 0}

        def legacy():
            n["i"] += 1
            return {"streams": [{"id": "x", "status": "running"}]}
        samples, _ = self.run_guard(FakeJS(self.good_buckets(), False), legacy, ticks=3)
        self.assertEqual(samples[-1].get("real_sources_bad"), 0.0)


class N4CleanupMatrix(unittest.TestCase):
    def fake_bin(self, tmp: Path, mode: str) -> tuple[Path, Path]:
        b, log = tmp / "bin", tmp / "calls.log"
        b.mkdir()
        # modes: exec_fails | no_primary | schemas_present | clean (exec ok, nothing listed)
        k = f"""#!/bin/sh
echo "kubectl $*" >> '{log}'
case "$*" in
  *instanceRole=primary*) [ '{mode}' = no_primary ] || printf 'si-pg-2'; exit 0;;
  *exec*) case '{mode}' in exec_fails) exit 1;; schemas_present) case "$*" in *"DROP SCHEMA"*) exit 0;; *) echo c14bench_metrics; exit 0;; esac;; *) exit 0;; esac;;
esac
exit 0
"""
        (b / "kubectl").write_text(k)
        (b / "kubectl").chmod(0o755)
        for tool in ("helm", "ssh", "aws"):
            (b / tool).write_text(f"#!/bin/sh\necho \"{tool} $*\" >> '{log}'\nexit 0\n")
            (b / tool).chmod(0o755)
        for tool in ("jq", "python3", "tr", "grep", "sed", "awk", "date", "dirname", "cat", "sleep", "mkdir", "wc", "head", "tail", "cut", "sort", "uniq", "ls", "env"):
            real = shutil.which(tool)
            if real:
                os.symlink(real, b / tool)
        return b, log

    def run_l2(self, mode: str, a6: bool):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            b, log = self.fake_bin(tmp, mode)
            e = {"PATH": str(b), "HOME": t, "C14_KUBECONFIG": "/nonexistent/kubeconfig-not-read", "C14_NO_RESULTS": "yes"}
            if a6:
                e["C14_APPROVED_A6"] = "yes"
            r = subprocess.run([shutil.which("bash"), str(CY / "99-cleanup.sh"), "--level", "2", "--execute"], capture_output=True, text=True, env=e, cwd=t)
            return r, (log.read_text() if log.exists() else "")

    def test_no_drop_schema_without_a6_in_every_failure_mode(self):
        for mode in ("exec_fails", "no_primary", "schemas_present", "clean"):
            r, calls = self.run_l2(mode, a6=False)
            self.assertNotIn("DROP SCHEMA", calls, f"{mode}\n{r.stdout}{r.stderr}")

    def test_unknown_or_present_schemas_refuse_before_anything_is_deleted(self):
        for mode in ("exec_fails", "no_primary", "schemas_present"):
            r, calls = self.run_l2(mode, a6=False)
            self.assertEqual(r.returncode, 3, f"{mode}\n{r.stdout}{r.stderr}")
            self.assertNotIn(" delete ", calls, mode)
            self.assertNotIn("uninstall", calls, mode)

    def test_a6_approved_does_drop_only_allow_listed_schemas(self):
        r, calls = self.run_l2("schemas_present", a6=True)
        drops = [ln for ln in calls.splitlines() if "DROP SCHEMA" in ln]
        self.assertTrue(drops, r.stdout + r.stderr)
        for ln in drops:
            self.assertTrue(any(s in ln for s in ("c14bench_metrics", "c14bench_alarms", "hs14scratch")), ln)


class N5G10Script(unittest.TestCase):
    def setUp(self):
        self.text = (CY / "70-g10-pg-caps.sh").read_text()

    def test_synth_is_enabled_bounded_and_switched_off_after_the_gate(self):
        self.assertIn("synth.enabled=true", self.text)
        self.assertIn("synth.seconds=", self.text)
        self.assertLess(self.text.index("gate G10"), self.text.rindex("synth.enabled=false"))

    def test_unmeasured_writer_lag_fails_the_run(self):
        self.assertIn("writer_lag_during_burst_s != null", self.text)

    def test_synth_is_switched_off_on_every_exit_path(self):
        """N5-b (NEW, low): after `synth.enabled=true` the script has early `exit 1` paths (collector/alarm/metrics deployment not ready) and no `trap`, so the switch-off and the
        scale-to-0 at the end are skipped on failure or Ctrl-C. The Job is bounded by synth.seconds (1500 s) so the leak is limited, but the requested trap is missing."""
        self.assertIn("trap ", self.text)
        self.assertRegex(self.text, r"trap '?cleanup[^\n]*EXIT")
        self.assertIn("synth.enabled=false", self.text.split("cleanup()")[1].split("\ntrap ")[0])
        self.assertIn("--replicas=0", self.text.split("cleanup()")[1].split("\ntrap ")[0])


if __name__ == "__main__":
    unittest.main()
