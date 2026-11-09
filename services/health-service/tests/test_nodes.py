from __future__ import annotations

import json
import unittest

from health_service import nodes as N

from .fakes import node_value


def enc(doc) -> bytes:
    return json.dumps(doc).encode()


def pods_doc(node="n1", at=1000.0, seq=1, **pods):
    return {"schema": "si.node.pods", "v": 1, "node": node, "at": at, "seq": seq, "truncated": 0, "pods": pods}


class Validation(unittest.TestCase):
    def test_a_good_value_passes(self):
        self.assertEqual(N.parse(enc(node_value()))["node"], "tsanalyzer")

    def test_unknown_fields_are_ignored_tolerant_reader(self):
        v = node_value()
        v["future"] = {"x": 1}
        v["kernel"]["udp"]["BrandNew"] = 5
        self.assertIn("future", N.parse(enc(v)))

    def test_poison_values(self):
        cases = {"bad json": b"{not json", "not an object": b"[1,2]", "wrong schema": enc({**node_value(), "schema": "si.other"}), "wrong version": enc({**node_value(), "v": 2}),
                 "negative counter": enc({**node_value(), "kernel": {**node_value()["kernel"], "oom_kill": -1}}),
                 "negative udp": enc({**node_value(udp_rcvbuf=-5)}), "NaN": b'{"schema":"si.node.state","v":1,"node":"n","at":NaN,"seq":1,"kernel":{},"interfaces":[]}',
                 "Infinity": enc(node_value()).replace(b'"percent":10.0', b'"percent":Infinity') if b'"percent":10.0' in enc(node_value()) else b"{Infinity}",
                 "too large": b"x" * (N.MAX_VALUE + 1), "no node": enc({**node_value(), "node": ""}), "string seq": enc({**node_value(), "seq": "1"}),
                 "bool seq": enc({**node_value(), "seq": True}), "nic without name": enc({**node_value(), "interfaces": [{"rx_bytes": 1}]}),
                 "negative nic counter": enc({**node_value(), "interfaces": [{"name": "a", "rx_bytes": 1, "tx_bytes": 1, "rx_errors": -1, "rx_drops": 0, "tx_errors": 0, "tx_drops": 0}]}),
                 "pods wrong width": enc(pods_doc(u1=[1, 2])), "pods negative": enc(pods_doc(u1=[1, -2, 3, 4, 5])), "pods not an object": enc({**pods_doc(), "pods": []})}
        for name, raw in cases.items():
            with self.subTest(name):
                with self.assertRaises(N.Invalid):
                    N.parse(raw)

    def test_pods_value_with_null_files_is_valid(self):
        self.assertIn("u1", N.parse(enc(pods_doc(u1=[1, None, 3, None, 5])))["pods"])


class Cache(unittest.TestCase):
    def test_latest_per_node_and_replays_never_go_backwards(self):
        c = N.NodeCache(clock=lambda: 50.0)
        c.on_entry("n1", enc(node_value("n1", 100.0, 5)))
        c.on_entry("n1", enc(node_value("n1", 90.0, 4)))                    # a re-sync replays an older value
        self.assertEqual(c.get("n1").value["seq"], 5)
        c.on_entry("n1", enc(node_value("n1", 105.0, 6)))
        self.assertEqual(c.get("n1").value["seq"], 6)

    def test_key_is_not_the_node_name(self):
        c = N.NodeCache()
        c.on_entry("ip-10-0-0-1_ec2_internal", enc(node_value("ip-10-0-0-1.ec2.internal")))
        self.assertIsNotNone(c.get("ip-10-0-0-1.ec2.internal"))

    def test_poison_goes_to_the_bad_queue_and_the_good_sample_stays(self):
        c = N.NodeCache()
        c.on_entry("n1", enc(node_value("n1", 100.0, 1)))
        c.on_entry("n1", b"garbage")
        c.on_entry("n1", enc({**node_value("n1", 101.0, 2), "kernel": {"udp": {"RcvbufErrors": -1}}}))
        c.on_entry("n1.pods", enc(node_value("n1")))                         # a state value under a pods key
        bad = c.take_bad()
        self.assertEqual(len(bad), 3)
        self.assertEqual(bad[0].raw, b"garbage")
        self.assertEqual(c.get("n1").value["seq"], 1)
        self.assertEqual(c.take_bad(), [])
        self.assertEqual(c.bad_total, 3)

    def test_raw_is_capped_at_64_kib(self):
        c = N.NodeCache()
        c.on_entry("n1", b"x" * 200_000)
        self.assertEqual(len(c.take_bad()[0].raw), N.RAW_KEEP)

    def test_a_deleted_key_removes_the_node(self):
        c = N.NodeCache()
        c.on_entry("n1", enc(node_value("n1")))
        c.on_entry("n1", None)
        self.assertIsNone(c.get("n1"))

    def test_pods_keep_the_last_two_samples(self):
        c = N.NodeCache()
        c.on_entry("n1", enc(node_value("n1")))
        for i in range(3):
            c.on_entry("n1.pods", enc(pods_doc("n1", 1000.0 + 5 * i, i + 1, u1=[i, 1, 1, 0, 1])))
        got = c.pods_for("n1")
        self.assertEqual([e.value["seq"] for e in got], [2, 3])


class Accounting(unittest.TestCase):
    def test_tree_cpu_is_percent_of_all_cores_and_working_set_subtracts_inactive_file(self):
        c = N.NodeCache()
        c.on_entry("n1", enc(node_value("n1", cores=4)))
        c.on_entry("n1.pods", enc(pods_doc("n1", 1000.0, 1, a=[1_000_000, 500, 100, 0, 3], b=[0, 50, 0, 0, 1], other=[9, 9, 0, 0, 9])))
        c.on_entry("n1.pods", enc(pods_doc("n1", 1005.0, 2, a=[1_000_000 + 10_000_000, 600, 150, 1, 4], b=[5_000_000, 70, 0, 0, 1], other=[99_000_000, 9, 0, 0, 9])))
        info = {"a": {"namespace": "streaminsight-staging", "name": "pa"}, "b": {"namespace": "streaminsight-ingest", "name": "pb"}, "other": {"namespace": "kube-system", "name": "x"}}
        acct = N.pod_accounting(c.pods_for("n1"), info, ("streaminsight-staging", "streaminsight-ingest"), 4)
        # a used 10 s of CPU in 5 s = 2 cores, b 1 core: 3 of 4 cores = 75 %; kube-system is not part of the tree
        self.assertAlmostEqual(acct["cpu_percent"], 75.0)
        self.assertEqual(acct["working_set_bytes"], (600 - 150) + 70)
        self.assertEqual(acct["processes"], 5)
        self.assertEqual(sorted(acct["pods"]), ["a", "b"])
        self.assertAlmostEqual(acct["pods"]["a"]["cpu_cores"], 2.0)

    def test_one_sample_gives_zero_cpu_and_no_samples_gives_zeros(self):
        c = N.NodeCache()
        c.on_entry("n1", enc(node_value("n1")))
        c.on_entry("n1.pods", enc(pods_doc("n1", 1000.0, 1, a=[5, 100, 0, 0, 1])))
        info = {"a": {"namespace": "ns", "name": "pa"}}
        self.assertEqual(N.pod_accounting(c.pods_for("n1"), info, ("ns",), 4)["cpu_percent"], 0.0)
        self.assertEqual(N.pod_accounting([], info, ("ns",), 4), {"cpu_percent": 0.0, "working_set_bytes": 0, "processes": 0, "pods": {}})

    def test_a_cpu_counter_that_went_down_counts_zero_not_negative(self):
        c = N.NodeCache()
        c.on_entry("n1", enc(node_value("n1")))
        c.on_entry("n1.pods", enc(pods_doc("n1", 1000.0, 1, a=[900, 1, 0, 0, 1])))
        c.on_entry("n1.pods", enc(pods_doc("n1", 1005.0, 2, a=[10, 1, 0, 0, 1])))
        self.assertEqual(N.pod_accounting(c.pods_for("n1"), {"a": {"namespace": "ns", "name": "p"}}, ("ns",), 1)["cpu_percent"], 0.0)


if __name__ == "__main__":
    unittest.main()
