"""Release 2.2.0 package 2A: the analysis clock must survive packet loss and reconnects (plan section 2)."""
from __future__ import annotations

import random
import unittest

from streamscope.analyzer import TsAnalyzer

from .synth import AUDIO, Mux, lossy

RAMP = tuple(1 - 0.7 ** k for k in range(1, 15))     # each PCR interval loses more than the one before


def feed(analyzer: TsAnalyzer, mux: Mux, seconds: float, ratio: float = 0.0, rng=None, **kwargs) -> None:
    for _ in range(round(seconds / mux.SLOT_S)):
        packets = mux.packets(**kwargs)
        for packet in lossy(packets, ratio, rng) if ratio else packets:
            analyzer.feed_packet(packet)


def pts_errors(analyzer: TsAnalyzer) -> int:
    return analyzer.errors["PTS_error"]


class PtsClockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyzer, self.mux, self.rng = TsAnalyzer(), Mux(filler=260), random.Random(1)   # about 20 Mb/s
        feed(self.analyzer, self.mux, 2)

    def test_no_pts_error_after_a_loss_ramp(self) -> None:
        normal = self.analyzer.pcr_per_packet
        for ratio in RAMP:
            feed(self.analyzer, self.mux, self.mux.SLOT_S, ratio, self.rng)
        feed(self.analyzer, self.mux, 1)
        after_loss = pts_errors(self.analyzer)
        feed(self.analyzer, self.mux, 10)
        self.assertEqual(pts_errors(self.analyzer) - after_loss, 0)
        self.assertAlmostEqual(self.analyzer.pcr_per_packet / normal, 1.0, delta=0.05)

    def test_a_real_pts_gap_still_gives_one_error(self) -> None:
        feed(self.analyzer, self.mux, 0.8, no_pes=(AUDIO,))
        feed(self.analyzer, self.mux, 3)
        self.assertEqual(pts_errors(self.analyzer), 1)

    def test_a_wrong_value_is_replaced_after_three_good_steps(self) -> None:
        normal = self.analyzer.pcr_per_packet
        self.analyzer.pcr_per_packet = normal * 40
        feed(self.analyzer, self.mux, 5 * self.mux.SLOT_S)
        self.assertAlmostEqual(self.analyzer.pcr_per_packet / normal, 1.0, delta=0.05)

    def test_reconnect_forgets_the_clock_rate_and_the_last_pts(self) -> None:
        self.analyzer.reconnected()
        self.assertEqual((self.analyzer.pcr_per_packet, self.analyzer.last_main_pcr), (0.0, None))
        self.assertTrue(all(stats["last_pts_at"] is None for stats in self.analyzer.pes.values()))
        self.mux.slot += 500                     # the source went on for 10 s meanwhile
        feed(self.analyzer, self.mux, 3)
        self.assertEqual(pts_errors(self.analyzer), 0)
        self.assertEqual(self.analyzer.errors["PCR_discontinuity_error"], 0)
        self.assertGreater(self.analyzer.pcr_per_packet, 0)


if __name__ == "__main__":
    unittest.main()
