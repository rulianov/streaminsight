"""Cycle 22 W1: per-second state classification (streamscope/reporting/state.py)."""
import random
import unittest

from streamscope.reporting import state as st


def row(ts, br=5e6, cc=0, tei=0, sync=0, loss=0):
    return (ts, br, cc, tei, sync, loss, 0, 1.0, 0.0, 0.5)


class Classify(unittest.TestCase):
    def test_up_no_signal_and_seconds_from_timestamps(self):
        rows = [row(1000 + i + (0.03 if i % 2 else -0.02), 0 if 20 <= i < 35 else 5e6) for i in range(1, 60)]
        w = st.classify(rows, 1000, 1060, prev=row(1000))
        sec = w.seconds()
        self.assertAlmostEqual(sec["no_signal"], 15, delta=0.1)
        self.assertAlmostEqual(sec["up"] + sec["no_signal"] + sec["unknown"], 59, delta=0.1)

    def test_gap_is_unknown_and_long_gap_row_covers_one_second(self):
        rows = [row(t) for t in range(1001, 1011)] + [row(t) for t in range(1050, 1060)]
        w = st.classify(rows, 1000, 1060, prev=row(1000))
        sec = w.seconds()
        self.assertAlmostEqual(sec["unknown"], 39, delta=1e-6)  # 1010 -> 1049; the row at 1050 covers 1049-1050
        self.assertEqual([i[2] for i in w.intervals], ["up", "unknown", "up"])

    def test_short_jitter_gap_below_five_seconds_is_covered(self):
        rows = [row(1001), row(1005), row(1006)]
        w = st.classify(rows, 1000, 1006, prev=row(1000))
        self.assertEqual(w.seconds()["unknown"], 0)

    def test_trailing_time_depends_on_later_samples_or_enabled(self):
        rows = [row(t) for t in range(1001, 1011)]
        self.assertAlmostEqual(st.classify(rows, 1000, 1100, row(1000), trailing_unknown=True).seconds()["unknown"], 90)
        self.assertEqual(st.classify(rows, 1000, 1100, row(1000), trailing_unknown=False).seconds()["unknown"], 0)

    def test_no_previous_sample_means_nothing_before_the_first(self):
        w = st.classify([row(1050), row(1051)], 1000, 1100, None, trailing_unknown=False)
        self.assertEqual(w.intervals[0][0], 1049)

    def test_counter_reset_counts_zero_and_errored_seconds(self):
        rows = [row(1001, cc=5), row(1002, cc=8), row(1003, cc=2), row(1004, cc=2, loss=3), row(1005, cc=2)]
        w = st.classify(rows, 1000, 1005, prev=row(1000, cc=5))
        b = w.buckets[st.bucket_of(1001)]
        self.assertEqual(b["cc"], 3)
        self.assertEqual(b["loss_ts"], 3)
        self.assertAlmostEqual(b["errored_s"], 2)  # 1002 (cc +3) and 1004 (loss)

    def test_bucket_split_is_exact(self):
        rows = [row(899 + i) for i in range(1, 5)]
        w = st.classify(rows, 0, 1800, prev=row(899))
        self.assertAlmostEqual(w.buckets[0]["up_s"], 1.0)
        self.assertAlmostEqual(w.buckets[900]["up_s"], 3.0)

    def test_property_states_partition_the_covered_time(self):
        rnd = random.Random(3)
        for _ in range(50):
            t, rows = 1000.0, []
            for _ in range(300):
                t += rnd.choice([1, 1, 1, 0.98, 1.02, 3, 7, 30])
                rows.append(row(t, rnd.choice([0, 5e6, 5e6, 5e6])))
            start, end = 1000, int(t) - 5
            w = st.classify([r for r in rows if r[0] > start], start, end, prev=row(start), trailing_unknown=True)
            total = sum(e - s for s, e, _ in w.intervals)
            self.assertAlmostEqual(total, end - start, delta=1e-6)
            bucket_total = sum(b["up_s"] + b["no_signal_s"] + b["unknown_s"] for b in w.buckets.values())
            self.assertAlmostEqual(bucket_total, end - start, delta=1e-6)
            for a, b in zip(w.intervals, w.intervals[1:]):
                self.assertLessEqual(a[1], b[0] + 1e-9)


class Runs(unittest.TestCase):
    def test_flaps_merge_and_threshold(self):
        ivs = [[0, 100, "up"], [100, 104, "no_signal"], [104, 106, "up"], [106, 110, "no_signal"], [110, 200, "up"],
               [200, 203, "no_signal"], [203, 300, "up"]]
        runs = st.no_signal_runs(ivs, merge_gap_s=5)
        self.assertEqual(len(runs), 2)
        self.assertEqual((runs[0]["start"], runs[0]["end"], runs[0]["down_s"], runs[0]["flaps"]), (100, 110, 8, 1))
        outages, glitches = st.split_runs(runs, 10)
        self.assertEqual(len(outages), 1)
        self.assertEqual(len(glitches), 1)

    def test_unknown_never_merges(self):
        ivs = [[0, 5, "no_signal"], [5, 7, "unknown"], [7, 12, "no_signal"]]
        self.assertEqual(len(st.no_signal_runs(ivs, 5)), 2)

    def test_touching_pieces_merge(self):
        self.assertEqual(st.merge_touching([[0, 900, "up"], [900, 1800, "up"], [1800, 1810, "no_signal"]]),
                         [[0, 1800, "up", ""], [1800, 1810, "no_signal", ""]])


if __name__ == "__main__":
    unittest.main()
