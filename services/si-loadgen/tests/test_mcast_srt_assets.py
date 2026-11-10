import os
import tempfile
import unittest

from si_loadgen import assets, mcast, srtgen
from si_loadgen.ts import synth_ts


class McastSafety(unittest.TestCase):
    def test_only_the_dummy_interface_the_bench_groups_and_ttl_zero(self):
        groups = [mcast.group_address(i) for i in (1, 50, 235)]
        mcast.validate(groups, "si-bench0", 0)
        for bad_if in ("bond0", "eth0", "lo", "si-bench1", ""):
            with self.assertRaises(mcast.McastRefused):
                mcast.validate(groups, bad_if, 0)
        with self.assertRaises(mcast.McastRefused):
            mcast.validate(groups, "si-bench0", 1)                       # the default TTL of 1 would leave the host if the device were wrong
        with self.assertRaises(mcast.McastRefused):
            mcast.validate(groups, "si-bench0", 0, loop=False)
        for bad_group in ("239.1.1.1", "224.0.0.1", "239.255.15.1", "10.0.0.1"):
            with self.assertRaises(mcast.McastRefused):
                mcast.validate([bad_group], "si-bench0", 0)
        with self.assertRaises(mcast.McastRefused):
            mcast.validate([], "si-bench0", 0)

    def test_group_indexes_and_ranges(self):
        self.assertEqual(mcast.parse_groups("1-3,10"), [1, 2, 3, 10])
        self.assertEqual(mcast.group_address(235), "239.255.14.235")
        for bad in (0, 255, -1):
            with self.assertRaises(mcast.McastRefused):
                mcast.group_address(bad)

    def test_a_hardware_backed_or_missing_device_is_refused_before_any_socket(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(f"{d}/si-bench0")
            self.assertTrue(mcast.is_dummy_device(d))
            os.makedirs(f"{d}/si-bench0/device")                          # a physical NIC has a device link
            self.assertFalse(mcast.is_dummy_device(d))
            with self.assertRaises(mcast.McastRefused):
                mcast.open_senders(["239.255.14.1"], lambda i: 5000, sys_net=d)
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(mcast.McastRefused):
                mcast.open_senders(["239.255.14.1"], lambda i: 5000, sys_net=d)


class Srt(unittest.TestCase):
    def test_one_listener_per_probe_and_limits(self):
        p = srtgen.ports(25)
        self.assertEqual(len(p), 25)
        self.assertEqual(len({s for _, s in p}), 25)
        with self.assertRaises(ValueError):
            srtgen.ports(26)
        with self.assertRaises(ValueError):
            srtgen.ports(0)
        cmd = srtgen.srt_command(6000, 9000)
        self.assertIn("srt://:9000?mode=listener&latency=120", cmd)
        self.assertEqual(len(srtgen.service_ports(25)), 25)
        pc = srtgen.pacer_command("/opt/si-loadgen/ts/20.ts", 20, [6000, 6001])
        self.assertEqual(pc.count("--dest"), 2)


class Assets(unittest.TestCase):
    def test_ffmpeg_command_is_cbr_with_pcr_every_40_ms(self):
        cmd = assets.ffmpeg_command(20, "/tmp/x.ts")
        self.assertEqual(cmd[cmd.index("-muxrate") + 1], "20000000")
        self.assertEqual(cmd[cmd.index("-pcr_period") + 1], "40")
        self.assertEqual(cmd[cmd.index("-t") + 1], "10")

    def test_check_asset_accepts_the_right_rate_and_rejects_a_wrong_one(self):
        with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
            f.write(synth_ts(1.0, 5.0))
        self.addCleanup(os.unlink, f.name)
        actual = assets.check_asset(f.name, 5, tolerance=0.1)
        self.assertAlmostEqual(actual, 5.0, delta=0.5)
        with self.assertRaises(SystemExit):
            assets.check_asset(f.name, 20)


if __name__ == "__main__":
    unittest.main()
