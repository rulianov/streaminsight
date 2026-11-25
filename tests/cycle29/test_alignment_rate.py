"""Cycle 29: Video Inspector auto-align said the frame rates differ for two 60000/1001 files (59.9592 vs 59.9395 from single-interval medians)."""
import unittest

import numpy as np

from streamscope.alignment import frame_rate


def ticks(rate_num, rate_den, n, offset=0.0):
    """PTS on the 90 kHz clock, whole ticks, the way the Inspector index stores them."""
    exact = offset + np.arange(n) * 90000.0 * rate_den / rate_num
    return {"t": (np.floor(exact + .5) / 90000.0).tolist()}


class FrameRateTests(unittest.TestCase):
    def test_same_rate_files_agree_at_59_94_whatever_the_phase_and_length(self):
        rates = [frame_rate(ticks(60000, 1001, n, off)) for n, off in ((6172, 0.0), (6075, .4), (3000, 1.1), (999, 0.7))]
        for value in rates:
            self.assertAlmostEqual(value, 60000 / 1001, delta=1e-3)
        self.assertLess(max(rates) - min(rates), .002)

    def test_old_estimator_was_wrong_on_these_phases(self):
        t = np.asarray(ticks(60000, 1001, 6172)["t"])
        d = np.diff(t)
        self.assertGreater(abs(1 / np.median(d) - 60000 / 1001), .005)  # the bug the windowed estimate removes (single-interval median)

    def test_other_rates(self):
        for num, den in ((25, 1), (30000, 1001), (24000, 1001), (50, 1), (120000, 1001)):
            self.assertAlmostEqual(frame_rate(ticks(num, den, 2000, .3)), num / den, delta=num / den * 2e-5)

    def test_real_difference_is_still_visible(self):
        self.assertGreater(abs(frame_rate(ticks(60, 1, 4000)) - frame_rate(ticks(60000, 1001, 4000))), .05)
        self.assertGreater(abs(frame_rate(ticks(50, 1, 4000)) - frame_rate(ticks(60000, 1001, 4000))), 5)

    def test_gaps_and_short_files(self):
        index = ticks(30000, 1001, 1000)["t"]
        gap = index[:400] + [x + 90.0 for x in index[400:]]  # a 90 s outage in the middle
        self.assertAlmostEqual(frame_rate({"t": gap}), 30000 / 1001, delta=1e-3)
        self.assertAlmostEqual(frame_rate(ticks(25, 1, 60)), 25.0, delta=1e-3)  # shorter than one window
        with self.assertRaises(ValueError):
            frame_rate({"t": [0.0]})


if __name__ == "__main__":
    unittest.main()
