import os
import tempfile
import unittest

from si_loadgen import nodeprobe as N

STAT1 = """cpu  1000 0 500 8000 100 0 400 0 0 0
cpu0 500 0 250 4000 50 0 200 0 0 0
cpu1 500 0 250 4000 50 0 200 0 0 0
intr 1
"""
STAT2 = """cpu  1400 0 700 8600 100 0 700 0 0 0
cpu0 600 0 300 4300 50 0 450 0 0 0
cpu1 800 0 400 4300 50 0 250 0 0 0
"""


class Parsers(unittest.TestCase):
    def test_busy_and_softirq(self):
        t1, p1 = N.parse_stat(STAT1)
        t2, p2 = N.parse_stat(STAT2)
        self.assertAlmostEqual(N.busy_pct(t1, t2), 60.0, delta=0.01)       # 1500 jiffies in the interval, 600 idle
        share, cpu = N.softirq_share_pct(p1, p2)
        self.assertEqual(cpu, 0)
        self.assertAlmostEqual(share, 100 * 250 / 700, places=3)         # cpu0: +250 softirq of 700 jiffies

    def test_pressure_meminfo_snmp_softnet(self):
        p = N.parse_pressure("some avg10=1.50 avg60=0.50 avg300=0.10 total=123\nfull avg10=0.25 avg60=0.00 avg300=0.00 total=5\n")
        self.assertEqual((p["some_avg10"], p["full_avg10"], p["some_total"]), (1.5, 0.25, 123.0))
        self.assertEqual(N.parse_meminfo("MemTotal:  1000 kB\nMemAvailable:   500 kB\nHugePages_Total: 0\n")["MemAvailable"], 512000)
        snmp = "Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors\nUdp: 10 2 3 4 5 6\nIp: x\n"
        self.assertEqual(N.parse_snmp_udp(snmp)["RcvbufErrors"], 5)
        self.assertEqual(N.parse_softnet("0000000a 00000001 00000002 0 0 0\n00000014 00000000 00000001 0 0 0\n"), {"processed": 30, "dropped": 1, "time_squeeze": 3})
        self.assertEqual(N.count_nfs_mounts("1 2 0:5 / /a rw - nfs4 srv:/x rw\n3 4 0:6 / /b rw - ext4 /dev/x rw\n5 6 0:7 / /c rw - nfs srv:/y rw\n"), 2)

    def test_proc_stat_with_spaces_in_comm_and_pss(self):
        line = "123 (k3s server (x)) S 1 1 1 0 -1 4194560 100 0 0 0 250 150 0 0 20 0 30 0 100 1000 100 0"
        self.assertEqual(N.proc_cpu_seconds(line), 4.0)
        self.assertEqual(N.parse_smaps_rollup_pss("Rss: 10 kB\nPss: 8 kB\n"), 8192)
        self.assertEqual(N.parse_cgroup_stat("anon 100\nfile 5\nsock 7\nfoo bar\n"), {"anon": 100, "file": 5, "sock": 7})


class Sampler(unittest.TestCase):
    def test_two_samples_make_rates_and_a_k3s_figure(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        proc = d.name
        os.makedirs(f"{proc}/net")
        os.makedirs(f"{proc}/pressure")
        os.makedirs(f"{proc}/77")
        os.makedirs(f"{proc}/self")
        open(f"{proc}/77/comm", "w").write("k3s-server\n")
        open(f"{proc}/meminfo", "w").write("MemTotal: 67108864 kB\nMemAvailable: 33554432 kB\n")
        open(f"{proc}/pressure/cpu", "w").write("some avg10=2.00 avg60=1.00 avg300=1.00 total=1\n")
        open(f"{proc}/net/snmp", "w").write("Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors\nUdp: 1 0 0 0 0\n")
        open(f"{proc}/net/softnet_stat", "w").write("00000001 00000000 00000000\n")
        open(f"{proc}/self/mountinfo", "w").write("")
        now = [1000.0]

        def write(stat, k3s_ticks):
            open(f"{proc}/stat", "w").write(stat)
            open(f"{proc}/77/stat", "w").write(f"77 (k3s-server) S 1 1 1 0 -1 0 0 0 0 0 {k3s_ticks} 0 0 0 20 0 1 0 1 1 1 0")
            open(f"{proc}/77/statm", "w").write("100 25000 0 0 0 0 0")
        write(STAT1, 0)
        s = N.NodeSampler(proc=proc, root_fs=d.name, db_dir=d.name, clock=lambda: now[0])
        first = s.sample()
        self.assertNotIn("node_cpu_busy_pct", first)
        self.assertAlmostEqual(first["mem_available_gib"], 32.0)
        now[0] = 1005.0
        write(STAT2, 1000)                      # 10 s of CPU in 5 s of wall time: 2 cores
        second = s.sample()
        self.assertAlmostEqual(second["node_cpu_busy_pct"], 60.0, delta=0.01)
        self.assertGreater(second["softirq_max_cpu_pct"], 30)
        self.assertAlmostEqual(second["k3s_cpu_cores"], 2.0, delta=0.01)
        self.assertEqual(second["psi_cpu_some_avg10"], 2.0)
        self.assertIn("rootfs_free_gb", second)


if __name__ == "__main__":
    unittest.main()


class PodCgroups(unittest.TestCase):
    def test_pod_sample_sums_the_pod_slices_and_finds_them_by_uid(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = d.name
        pod = f"{root}/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod1234_abcd.slice"
        os.makedirs(pod)
        open(f"{pod}/memory.current", "w").write("1000\n")
        open(f"{pod}/memory.peak", "w").write("2000\n")
        open(f"{pod}/memory.stat", "w").write("anon 600\nfile 300\nsock 50\nkernel 20\n")
        open(f"{pod}/cpu.stat", "w").write("usage_usec 5000\nnr_throttled 2\nthrottled_usec 7\n")
        self.assertEqual(N.pod_cgroups(root, "1234-abcd"), [pod])
        s = N.pod_cgroup_sample([pod, pod])
        self.assertEqual((s["memory_current"], s["memory_peak"], s["sock"], s["cpu_usage_usec"], s["nr_throttled"]), (2000, 4000, 100, 10000, 4))
        self.assertEqual(N.pod_cgroups(root, "nope"), [])


UDP = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  100: 0100000E:1388 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 5001 2 ffff 7
  101: 010EFFEF:1388 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 5002 2 ffff 11
  102: 00000000:1389 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 5003 2 ffff 5
  103: 00000000:2710 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 5004 2 ffff 40
"""


class UdpSockets(unittest.TestCase):
    def test_parse_and_classify(self):
        socks = N.parse_proc_udp(UDP)
        self.assertEqual(socks[0], ("0100000E", 5000, 5001, 7))
        ports = N.parse_port_ranges("5000-5300")
        self.assertEqual([N.is_bench_udp_socket(a, p, ports) for a, p, _, _ in socks], [True, True, True, False])
        self.assertTrue(N.is_bench_udp_socket("010EFFEF", 9999, []))             # 239.255.14.1 whatever the port
        self.assertFalse(N.is_bench_udp_socket("0100000E", 5000, []))
        self.assertEqual(N.parse_port_ranges(""), [])

    def test_bench_drops_are_cumulative_and_survive_a_closed_socket(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        os.makedirs(f"{d.name}/net")
        s = N.NodeSampler(proc=d.name, root_fs=d.name, db_dir=d.name)

        def total(text):
            open(f"{d.name}/net/udp", "w").write(text)
            return s._bench_udp_drops()
        self.assertEqual(total(UDP), 7 + 11 + 5)                                  # the real socket on port 10000 (40 drops) is not counted
        self.assertEqual(total(UDP.replace("ffff 7", "ffff 9")), 25)              # +2 on one bench socket
        lines = UDP.split("\n")
        self.assertEqual(total(lines[0] + "\n" + lines[3] + "\n"), 25)            # two bench sockets closed: the total never goes down
        self.assertEqual(total(UDP.replace("ffff 5", "ffff 8")), 25 + 7 + 11 + 3)  # reopened sockets are new sockets (their drops count again), +3 on the one that stayed
