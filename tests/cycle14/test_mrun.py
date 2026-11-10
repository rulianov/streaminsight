import json
import subprocess
import sys
import unittest
from pathlib import Path

from . import mrun as M

HERE = Path(__file__).resolve().parent


class Plan(unittest.TestCase):
    def test_seven_runs_pair_any_and_group_and_end_with_distinct_ports(self):
        r = M.runs(119)
        self.assertEqual([(x["sockets"], x["bind"], x["distinct_ports"]) for x in r],
                         [(50, "any", False), (50, "group", False), (100, "any", False), (100, "group", False), (119, "any", False), (119, "group", False), (100, "any", True)])
        self.assertEqual([x["run"] for x in r], list(range(1, 8)))

    def test_runs_above_the_pod_headroom_are_dropped(self):
        self.assertEqual([x["sockets"] for x in M.runs(60)], [50, 50, 60, 60])
        self.assertEqual([x["sockets"] for x in M.runs(300)][4:6], [235, 235])
        self.assertEqual([x['sockets'] for x in M.runs(40)], [40, 40])
        self.assertEqual(M.runs(0), [])

    def test_ports_one_or_per_group(self):
        common, distinct = M.runs(119)[0], M.runs(119)[6]
        self.assertEqual({M.port_for(common, i) for i in range(1, 51)}, {5000})
        self.assertEqual([M.port_for(distinct, i) for i in (1, 2, 100)], [5001, 5002, 5100])        # the sender uses base + group index

    def test_crs_use_the_dummy_interface_the_bench_label_and_the_right_bind(self):
        for run in M.runs(119):
            items = M.crs(run)
            self.assertEqual(len(items), run["sockets"])
            for i, cr in enumerate(items, 1):
                self.assertEqual(cr["metadata"]["labels"]["streaminsight.io/bench"], "c14")
                self.assertEqual(cr["spec"]["interface"], "si-bench0")
                self.assertEqual(cr["spec"]["bindGroupAddress"], run["bind"] == "group")
                self.assertEqual(cr["spec"]["url"], f"udp://239.255.14.{i}:{M.port_for(run, i)}")
                self.assertIn("link", cr["spec"])                                                 # required by the CRD
        self.assertEqual(len({cr["metadata"]["name"] for run in M.runs(119) for cr in M.crs(run)}), 50 + 50 + 100 + 100 + 119 + 119 + 100)

    def test_every_group_is_inside_the_bench_range(self):
        for run in M.runs(300):
            for cr in M.crs(run):
                host = cr["spec"]["url"].split("//")[1].split(":")[0]
                self.assertTrue(host.startswith("239.255.14."), host)


class Pods(unittest.TestCase):
    def test_pods_are_bench_multicast_host_pods_pinned_by_hostname(self):
        run = M.runs(119)[1]
        created = {"items": [{**cr, "metadata": {**cr["metadata"], "uid": f"u{i}"}} for i, cr in enumerate(M.crs(run))]}
        out = M.pods(run, created, "r/probe:1.2.0-abc-bench", "tsanalyzer")
        self.assertEqual(len(out), 50)
        p = out[0]
        self.assertTrue(p["spec"]["hostNetwork"])
        self.assertEqual(p["spec"]["nodeSelector"], {"kubernetes.io/hostname": "tsanalyzer"})
        self.assertEqual((p["metadata"]["namespace"], p["spec"]["priorityClassName"]), ("si-c14-bench", "si-bench"))
        self.assertEqual(p["metadata"]["labels"]["streaminsight.io/bench"], "c14")
        self.assertEqual(p["metadata"]["ownerReferences"][0]["uid"], "u0")
        self.assertIn('"interface":"si-bench0"', p["metadata"]["annotations"]["streaminsight.io/spec"])
        self.assertIn('"bindGroupAddress":true', p["metadata"]["annotations"]["streaminsight.io/spec"])
        self.assertNotIn("streaminsight.io/if-media", json.dumps(p["spec"]))                   # the production label (bond0) is never used

    def test_cli_prints_a_list_and_refuses_a_missing_cr(self):
        r = subprocess.run([sys.executable, str(HERE / "mrun.py"), "plan", "--h", "119"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(json.loads(r.stdout)), 7)
        with self.assertRaises(SystemExit):
            M.pods(M.runs(119)[0], {"items": []}, "r/p:1", "n")


class Step0(unittest.TestCase):
    def test_step0_is_one_group_one_probe(self):
        run = M.step0()
        self.assertEqual((run["run"], run["sockets"], run["groups"]), (0, 1, "1-1"))
        crs = M.crs(run)
        self.assertEqual([c["metadata"]["name"] for c in crs], ["c14-m0-001"])
        self.assertEqual(crs[0]["spec"]["url"], "udp://239.255.14.1:5000")

    def test_probe_running_reads_the_collector_row_and_the_bitrate(self):
        from . import figures as F
        row = lambda **v: [{"ts": 1, "kind": "probes", "name": "", "data": {"abc123": {"id": "c14-m0-001", "status": "running", "bitrate_bps": 5.1e6, **v}}}]
        self.assertTrue(F.probe_running(row(), "c14-m0-", 5.0))
        self.assertFalse(F.probe_running(row(bitrate_bps=2e6), "c14-m0-", 5.0))
        self.assertFalse(F.probe_running(row(status="error"), "c14-m0-", 5.0))
        self.assertFalse(F.probe_running([], "c14-m0-", 5.0))

    def test_cli_exit_code_follows_the_probe(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write(json.dumps({"ts": 1, "kind": "probes", "name": "", "data": {"k": {"id": "c14-m0-001", "status": "running", "bitrate_bps": 5e6}}}) + "\n")
        r = subprocess.run([sys.executable, str(HERE / "figures.py"), "PROBE_RUNNING", f.name, "--source-prefix", "c14-m0-", "--mbps", "5"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        r = subprocess.run([sys.executable, str(HERE / "figures.py"), "PROBE_RUNNING", f.name, "--source-prefix", "c14-m9-", "--mbps", "5"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)


if __name__ == "__main__":
    unittest.main()
