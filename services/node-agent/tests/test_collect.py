from __future__ import annotations

import json
import unittest

from node_agent import legacy_vendored
from node_agent.collect import Collector, parse_softnet, parse_udp, scan_pods, uid_of
from node_agent.config import Config, node_key

from .helpers import SNMP, UID_A, UID_B, FakeHost, cgroupfs_layout, make_config, make_tree, systemd_layout, tmpdir


class Parsers(unittest.TestCase):
    def test_udp_all_columns(self):
        udp = parse_udp(SNMP)
        self.assertEqual(udp["RcvbufErrors"], 12)
        self.assertEqual(udp["InErrors"], 17)
        self.assertEqual(udp["InCsumErrors"], 2)
        self.assertEqual(udp["NoPorts"], 5)

    def test_softnet_sums_hex_columns_over_cpus(self):
        s = parse_softnet("0000a000 00000003 00000001\n00000010 0000000a 00000000\n")
        self.assertEqual(s, {"processed": 0xa010, "dropped": 13, "time_squeeze": 1})

    def test_uid_of_both_layouts(self):
        self.assertEqual(uid_of(f"pod{UID_A}"), UID_A)
        self.assertEqual(uid_of(f"kubepods-burstable-pod{UID_A.replace('-', '_')}.slice"), UID_A)
        self.assertIsNone(uid_of("kubepods-burstable.slice"))
        self.assertIsNone(uid_of("abc123container"))

    def test_node_key(self):
        self.assertEqual(node_key("ip-10-0-0-1.ec2.internal"), "ip-10-0-0-1_ec2_internal")
        self.assertEqual(node_key("tsanalyzer"), "tsanalyzer")


class Sample(unittest.TestCase):
    def setUp(self):
        self.root = make_tree(tmpdir())
        self.cfg = make_config(self.root)
        self.col = Collector(self.cfg, FakeHost(), clock=lambda: 1_762_700_000.5, interfaces=lambda: [{"name": "bond0", "address": "203.0.113.28"}])

    def test_shape_and_values(self):
        doc = self.col.sample(7)
        self.assertEqual((doc["schema"], doc["v"], doc["node"], doc["seq"], doc["at"]), ("si.node.state", 1, "tsanalyzer", 7, 1_762_700_000.5))
        self.assertEqual(doc["kernel"]["udp"]["RcvbufErrors"], 12)
        self.assertEqual(doc["kernel"]["softnet"]["dropped"], 5)
        self.assertEqual(doc["kernel"]["oom_kill"], 4)
        self.assertEqual(doc["net_core"], {"rmem_max": 134217728, "rmem_default": 212992, "netdev_max_backlog": 1000})
        self.assertEqual(doc["sockstat_udp"], {"inuse": 9, "mem_pages": 21})
        self.assertEqual(doc["errors"], [])
        self.assertEqual(doc["ipv4"], [{"name": "bond0", "address": "203.0.113.28"}])
        self.assertEqual(doc["disks"], [{"label": "Database", "path": "node:/var/lib/rancher/k3s/storage", "total_bytes": 100, "free_bytes": 30, "used_percent": 70.0}])
        self.assertAlmostEqual(doc["uptime_s"], 700000.5)
        json.dumps(doc, allow_nan=False)

    def test_nic_filter_keeps_physical_and_bond_drops_virtual(self):
        names = [n["name"] for n in self.col.sample(1)["interfaces"]]
        self.assertEqual(names, ["bond0", "eth0"])                       # veth, lo (excluded by name) and the plain bridge (no device) are gone

    def test_nic_include_adds_a_bridge_and_extras_are_read(self):
        col = Collector(make_config(self.root, NA_NIC_INCLUDE="^br-"), FakeHost())
        nics = {n["name"]: n for n in col.sample(1)["interfaces"]}
        self.assertIn("br-custom", nics)
        self.assertEqual((nics["bond0"]["rx_missed_errors"], nics["bond0"]["rx_fifo_errors"], nics["bond0"]["rx_over_errors"]), (1, 2, 3))
        self.assertEqual((nics["bond0"]["up"], nics["bond0"]["speed_mbps"], nics["eth0"]["up"]), (True, 10000, False))

    def test_a_failing_group_is_named_and_the_rest_is_published(self):
        self.col.host.fail_memory = True
        doc = self.col.sample(1)
        self.assertIsNone(doc["memory"])
        self.assertTrue(doc["errors"] and doc["errors"][0].startswith("host: OSError"))
        self.assertEqual(doc["kernel"]["udp"]["RcvbufErrors"], 12)

    def test_missing_proc_files_give_empty_groups_not_a_crash(self):
        col = Collector(make_config(tmpdir()), FakeHost())
        doc = col.sample(1)
        self.assertEqual(doc["kernel"]["udp"], {})
        self.assertIsNone(doc["kernel"]["oom_kill"])
        self.assertEqual(doc["net_core"], {})

    def test_vendored_kernel_counters_agree_with_the_agent_values(self):
        """The legacy function reads absolute /proc paths; feed it the same fixture files and require equal derived counters."""
        proc = self.root / "proc"
        original = legacy_vendored._read
        legacy_vendored._read = lambda p: (proc / p[len("/proc/"):]).read_text() if (proc / p[len("/proc/"):]).exists() else ""
        try:
            legacy = legacy_vendored.kernel_counters()
        finally:
            legacy_vendored._read = original
        doc = self.col.sample(1)
        self.assertEqual(legacy, {"udp_rcvbuf_errors": doc["kernel"]["udp"]["RcvbufErrors"], "udp_in_errors": doc["kernel"]["udp"]["InErrors"],
                                  "oom_kill": doc["kernel"]["oom_kill"], "softnet_dropped": doc["kernel"]["softnet"]["dropped"]})


class Pods(unittest.TestCase):
    def check(self, layout):
        root = tmpdir()
        layout(root / "cgroup")
        pods, truncated = scan_pods(root / "cgroup", 1000)
        self.assertEqual(truncated, 0)
        self.assertEqual(pods, {UID_A: [1000, 5000, 1000, 0, 7], UID_B: [2000, 6000, 2000, 1, 9]})

    def test_cgroupfs_layout(self):
        self.check(cgroupfs_layout)

    def test_systemd_layout(self):
        self.check(systemd_layout)

    def test_limit_truncates_and_counts(self):
        root = tmpdir()
        cgroupfs_layout(root / "cgroup")
        pods, truncated = scan_pods(root / "cgroup", 1)
        self.assertEqual((len(pods), truncated), (1, 1))

    def test_unreadable_file_is_null(self):
        root = tmpdir()
        cgroupfs_layout(root / "cgroup")
        (root / "cgroup" / "kubepods" / f"pod{UID_B}" / "pids.current").unlink()
        pods, _ = scan_pods(root / "cgroup", 10)
        self.assertIsNone(pods[UID_B][4])

    def test_missing_root_is_empty(self):
        self.assertEqual(scan_pods(tmpdir() / "nope", 10), ({}, 0))

    def test_pods_sample_shape(self):
        root = tmpdir()
        make_tree(root)
        cgroupfs_layout(root / "cgroup")
        doc = Collector(make_config(root), FakeHost()).pods_sample(3)
        self.assertEqual((doc["schema"], doc["v"], doc["seq"], doc["truncated"]), ("si.node.pods", 1, 3, 0))
        self.assertEqual(len(doc["pods"]), 2)


class ConfigTests(unittest.TestCase):
    def test_node_name_required_and_interval_bounds(self):
        with self.assertRaises(ValueError):
            Config.from_env({})
        with self.assertRaises(ValueError):
            Config.from_env({"NODE_NAME": "n", "NA_INTERVAL_S": "0"})
        with self.assertRaises(ValueError):
            Config.from_env({"NODE_NAME": "n", "NA_NIC_EXCLUDE": "("})

    def test_defaults(self):
        c = Config.from_env({"NODE_NAME": "n"})
        self.assertEqual((c.interval_s, c.http_port, c.bucket, c.cgroup_root, c.max_pods), (5.0, 9479, "NODE_STATE", "/host/cgroup", 1000))
        self.assertIn("veth", c.nic_exclude)


if __name__ == "__main__":
    unittest.main()
