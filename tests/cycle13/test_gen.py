"""d_gen.py: the pacer holds the requested rate, steps without a gap, and pads with null packets."""
from __future__ import annotations

import collections
import tempfile
import unittest
from pathlib import Path

import tests.cycle13.d_gen as gen


class GenTests(unittest.TestCase):
    def test_fill_prefers_real_packets_and_pads_with_nulls(self):
        real = bytes([0x47, 0x01, 0x00, 0x10]) + bytes(184)
        q = collections.deque([real, real])
        data = gen.fill(q, 7)
        self.assertEqual(len(data), 1316)
        packets = [data[i:i + 188] for i in range(0, 1316, 188)]
        self.assertEqual(packets[:2], [real, real])
        self.assertTrue(all(p == gen.NULL_PACKET for p in packets[2:]))
        self.assertTrue(all(p[0] == 0x47 for p in packets))

    def test_pacer_rate_and_step(self):
        pacer = gen.Pacer(20.0, 0.0)
        sent = 0
        t = 0.0
        for _ in range(2500):                                   # 10 s in 4 ms ticks
            t += 0.004
            sent += pacer.due(t)
        self.assertAlmostEqual(sent * 1316 * 8 / 10 / 1e6, 20.0, delta=0.05)
        sent = 0
        start = t
        for _ in range(2500):
            t += 0.004
            sent += pacer.due(t, 40.0)                          # the step: no restart, same pacer
        self.assertAlmostEqual(sent * 1316 * 8 / (t - start) / 1e6, 40.0, delta=0.1)

    def test_rate_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "rate"
            self.assertEqual(gen.read_rate(str(path), 7.0), 7.0)
            path.write_text("40\n")
            self.assertEqual(gen.read_rate(str(path), 7.0), 40.0)
            path.write_text("garbage")
            self.assertEqual(gen.read_rate(str(path), 7.0), 7.0)

    def test_reader_resyncs_on_the_sync_byte(self):
        import io
        q = collections.deque()
        good = bytes([0x47]) + bytes(187)
        gen.reader(io.BytesIO(b"\x00\x01" + good + good), q)
        self.assertEqual(len(q), 2)


if __name__ == "__main__":
    unittest.main()
