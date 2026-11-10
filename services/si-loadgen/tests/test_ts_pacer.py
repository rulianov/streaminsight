"""TsLoop continuity, the Verifier, the pacer's schedule (fake clock) and a real UDP loopback run."""
from __future__ import annotations

import socket
import threading
import time
import unittest

from si_loadgen import pacer as P
from si_loadgen.ts import DGRAM, TS, TsLoop, Verifier, decode_pcr, decode_pts, encode_pcr, encode_pts, synth_ts


class Codec(unittest.TestCase):
    def test_pts_and_pcr_round_trip(self):
        for v in (0, 1, 90_000, (1 << 33) - 1, 123456789):
            self.assertEqual(decode_pts(encode_pts(2, v)), v)
        for v in (0, 299, 300, 27_000_000 * 3, (1 << 33) * 300 - 1):
            self.assertEqual(decode_pcr(encode_pcr(v)), v)


class Loop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = synth_ts(seconds=2.0, mbps=3.0)
        cls.loop = TsLoop.parse(cls.data)

    def test_synth_is_clean_and_whole_datagrams(self):
        v = Verifier()
        v.feed(self.data)
        self.assertEqual(v.result()["cc_errors"], 0)
        self.assertEqual(len(self.data) % DGRAM, 0, "the synthetic file must be a whole number of datagrams")

    def test_period_and_rate(self):
        self.assertAlmostEqual(self.loop.period_s, 2.0, places=6)
        self.assertEqual(self.loop.period_27 % 300, 0)
        self.assertAlmostEqual(self.loop.rate_bps / 1e6, 3.0, delta=0.15)

    def test_twenty_loops_have_no_cc_pcr_or_pts_discontinuity(self):
        v, buf = Verifier(), bytearray(len(self.data))
        for j in range(20):
            v.feed(self.loop.fill(buf, j))
        r = v.result()
        self.assertEqual((r["cc_errors"], r["pcr_jumps"], r["pts_regress"]), (0, 0, 0), r)

    def test_loop_zero_is_the_original_and_loop_one_differs_only_in_timing_and_cc(self):
        buf = bytearray(len(self.data))
        self.assertEqual(bytes(self.loop.fill(buf, 0)), self.data)
        one = bytes(self.loop.fill(buf, 1))
        self.assertEqual(len(one), len(self.data))
        self.assertNotEqual(one, self.data)
        self.assertEqual(one[0::TS], self.data[0::TS])                                  # sync bytes
        # the PES payload filler is untouched
        self.assertEqual(one.count(b"\xaa" * 40), self.data.count(b"\xaa" * 40))

    def test_pcr_advances_by_exactly_one_period_per_loop(self):
        buf = bytearray(len(self.data))
        first0 = decode_pcr(self.loop.fill(buf, 0)[self.loop.pcr_off[0]:self.loop.pcr_off[0] + 6])
        first3 = decode_pcr(self.loop.fill(buf, 3)[self.loop.pcr_off[0]:self.loop.pcr_off[0] + 6])
        self.assertEqual(first3 - first0, 3 * self.loop.period_27)

    def test_timestamps_wrap_cleanly(self):
        buf = bytearray(len(self.data))
        j = ((1 << 33) * 300) // self.loop.period_27 + 1                                # past the 2^33 wrap of the PCR base
        out = self.loop.fill(buf, j)
        self.assertLess(decode_pcr(out[self.loop.pcr_off[0]:self.loop.pcr_off[0] + 6]), (1 << 33) * 300)

    def test_a_dropped_packet_is_a_cc_error_in_the_verifier(self):
        v = Verifier()
        packets = [self.data[i:i + TS] for i in range(0, len(self.data), TS)]
        del packets[40]                                                               # one packet lost
        v.feed(b"".join(packets))
        self.assertGreaterEqual(v.cc_errors, 1)

    def test_garbage_is_refused(self):
        with self.assertRaises(ValueError):
            TsLoop.parse(b"\x00" * 188)
        with self.assertRaises(ValueError):
            TsLoop.parse(b"\x47" * 100)


class Schedule(unittest.TestCase):
    def test_absolute_deadlines_no_drift(self):
        loop = TsLoop.parse(synth_ts(seconds=1.0, mbps=2.0))
        now = [0.0]
        sent_at: list[float] = []
        sleeps: list[float] = []

        def sleep(d):
            sleeps.append(d)
            now[0] += d + 0.0003                                                       # oversleeps by 0.3 ms every time

        pacer = P.Pacer(loop, lambda view: sent_at.append(now[0]), clock=lambda: now[0], sleep=sleep)
        pacer.run(max_loops=2)
        n = pacer.dgrams_per_loop * 2
        self.assertEqual(len(sent_at), n)
        # the average rate is exact despite the oversleep: the last datagram is at about (n-1) * interval, not drifting by 0.3 ms each
        self.assertAlmostEqual(sent_at[-1], (n - 1) * pacer.interval, delta=0.01)
        self.assertEqual(pacer.loops, 2)

    def test_output_is_a_continuous_stream(self):
        loop = TsLoop.parse(synth_ts(seconds=0.5, mbps=2.0))
        out = bytearray()
        pacer = P.Pacer(loop, lambda view: out.extend(view), clock=lambda: 1e9, sleep=lambda d: None)
        pacer.run(max_loops=6)
        v = Verifier()
        v.feed(out)
        self.assertEqual(v.result()["cc_errors"], 0)
        self.assertEqual(v.result()["pcr_jumps"], 0)
        self.assertEqual(len(out), 6 * len(loop.data))

    def test_self_test(self):
        r = P.self_test()
        self.assertEqual(r["cc_errors"], 0)


class Udp(unittest.TestCase):
    def test_real_loopback_run_and_rate_check(self):
        import tempfile
        from pathlib import Path
        data = synth_ts(seconds=0.5, mbps=2.0)
        tmp = tempfile.NamedTemporaryFile(suffix=".ts", delete=False)
        tmp.write(data)
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink())
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(3)
        port = rx.getsockname()[1]
        started = time.monotonic()
        thread = threading.Thread(target=P.main, args=(["--file", tmp.name, "--mbps", "2", "--dest", f"127.0.0.1:{port}", "--max-loops", "2"],))
        thread.start()
        got, bytes_in = 0, 0
        try:
            while True:
                d = rx.recv(2048)
                got += 1
                bytes_in += len(d)
                self.assertEqual(len(d), DGRAM)
        except socket.timeout:
            pass
        thread.join()
        self.assertEqual(bytes_in, 2 * len(data))
        self.assertLess(time.monotonic() - started, 5)

    def test_profile_mismatch_exits_3(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.NamedTemporaryFile(suffix=".ts", delete=False)
        tmp.write(synth_ts(seconds=0.5, mbps=2.0))
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink())
        self.assertEqual(P.main(["--file", tmp.name, "--mbps", "20", "--dest", "127.0.0.1:9"]), 3)
        self.assertEqual(P.main(["--file", tmp.name, "--mbps", "2", "--verify", "4"]), 0)


if __name__ == "__main__":
    unittest.main()
