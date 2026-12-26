import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from streamscope import service_state as S
from streamscope.reporting import state as report_state


def run(*parts, start=1000.0, tracker=None):
    """Feed (seconds, flags) parts to a tracker, one sample per second; returns (tracker, time of the last sample)."""
    tracker = tracker or S.ServiceTracker()
    ts = tracker.at if tracker.at is not None else start
    for seconds, flags in parts:
        for _ in range(seconds):
            ts += 1.0
            tracker.update(ts, flags)
    return tracker, ts


class Flags(unittest.TestCase):
    def f(self, **kw):
        base = {"packets": 1000, "video": [256], "audio": [257, 258], "active": {256, 257, 258}}
        return S.second_flags(**{**base, **kw})

    def test_clean_second(self):
        self.assertEqual(self.f(), 0)

    def test_no_signal_excludes_bits_2_to_128(self):
        self.assertEqual(self.f(packets=0, sync_errors=3, pat=False, pmt=False, active=()), S.NO_SIGNAL)
        self.assertEqual(self.f(packets=0, socket_drops=1), S.NO_SIGNAL | S.MONITOR)

    def test_loss_limit_is_thirty_percent(self):
        self.assertEqual(self.f(packets=701, lost=299), S.ERRORED)
        self.assertEqual(self.f(packets=700, lost=300), S.HEAVY_LOSS)
        self.assertEqual(self.f(packets=1000, tei=300), S.HEAVY_LOSS)
        self.assertEqual(self.f(packets=500, lost=250, tei=100), S.HEAVY_LOSS)

    def test_errored(self):
        for kw in ({"lost": 1}, {"tei": 1}, {"cc": 1}, {"sync_errors": 1}):
            self.assertTrue(self.f(**kw) & S.ERRORED, kw)
        self.assertTrue(self.f(sync_errors=1) & S.SYNC_LOSS)

    def test_monitor_drops_do_not_blame_the_input(self):
        self.assertEqual(self.f(packets=500, lost=500, cc=9, socket_drops=3), S.MONITOR)
        self.assertEqual(self.f(active={256}, socket_drops=3), S.MONITOR | S.NO_AUDIO)

    def test_tables_video_and_audio(self):
        self.assertEqual(self.f(pat=False), S.NO_PAT)
        self.assertEqual(self.f(pmt=False), S.NO_PMT)
        self.assertEqual(self.f(active={257, 258}), S.NO_VIDEO)
        self.assertEqual(self.f(active={256}), S.NO_AUDIO)
        self.assertEqual(self.f(active={256, 257}), S.PARTIAL)
        self.assertEqual(self.f(active=()), S.NO_VIDEO | S.NO_AUDIO)
        self.assertEqual(self.f(video=[256, 512], active={256, 257, 258}), S.PARTIAL)   # one of two programmes
        self.assertEqual(self.f(video=[], audio=[], active=()), 0)                      # no PMT known yet

    def test_classes_and_names(self):
        self.assertEqual(S.cause_names(S.ERRORED | S.NO_AUDIO | S.NO_SIGNAL | S.MONITOR),
                         ["NO_SIGNAL", "NO_AUDIO", "ERRORED"])
        self.assertTrue(S.is_severe(S.HEAVY_LOSS))
        self.assertFalse(S.is_severe(S.PARTIAL | S.ERRORED | S.MONITOR))
        self.assertTrue(S.is_errored(S.PARTIAL))
        self.assertFalse(S.is_errored(S.ERRORED | S.NO_AUDIO))
        self.assertFalse(S.is_errored(S.MONITOR))
        self.assertFalse(S.is_errored(None))
        self.assertEqual(S.track_counts([256], [257, 258], {256, 258}), {"video": [0, 1], "audio": [1, 2]})

    def test_gap_matches_reporting(self):
        self.assertEqual((S.GAP_S, S.SAMPLE_S), (report_state.GAP_S, report_state.SAMPLE_S))


class Machine(unittest.TestCase):
    def test_nine_ten_eleven_severe_seconds(self):
        for n, down in ((9, False), (10, True), (11, True)):
            tracker, _ = run((20, 0), (n, S.NO_AUDIO))
            snap = tracker.snapshot()
            self.assertEqual(snap["state"] == "down", down, n)
            self.assertEqual(snap["severe_s"], n)
            self.assertEqual(snap["since"], 1020.0 if down else 1000.0, "the ten seconds count as down")

    def test_nine_and_ten_good_seconds(self):
        for n, down in ((9, True), (10, False)):
            tracker, _ = run((20, 0), (30, S.NO_AUDIO), (n, 0))
            snap = tracker.snapshot()
            self.assertEqual(snap["state"] == "down", down, n)
            self.assertEqual(snap["good_s"], n)
            self.assertEqual(snap["since"], 1020.0 if down else 1050.0, "the ten seconds count as up")

    def test_jitter_of_the_sample_clock(self):
        for step in (0.97, 1.03):
            for n, down in ((9, False), (10, True)):
                tracker = S.ServiceTracker()
                ts = 0.0
                for flags, count in ((0, 5), (S.NO_SIGNAL, n)):
                    for _ in range(count):
                        ts += step
                        tracker.update(ts, flags)
                self.assertEqual(tracker.snapshot()["state"] == "down", down, (step, n))

    def test_mixed_causes_add_up(self):
        tracker, _ = run((20, 0), (4, S.NO_SIGNAL), (3, S.NO_PAT), (3, S.NO_AUDIO | S.PARTIAL))
        snap = tracker.snapshot()
        self.assertEqual(snap["state"], "down")
        self.assertEqual(snap["severe_flags"], S.NO_SIGNAL | S.NO_PAT | S.NO_AUDIO)

    def test_gap_neither_starts_nor_ends_down(self):
        tracker, ts = run((20, 0), (6, S.NO_SIGNAL))
        for i in range(6):                  # 6 s gap, then 6 more severe seconds: never ten in a row
            tracker.update(ts + 7 + i, S.NO_SIGNAL)
        self.assertEqual(tracker.snapshot()["state"], "up")
        tracker, ts = run((20, 0), (15, S.NO_SIGNAL), (6, 0))
        for i in range(6):
            tracker.update(ts + 60 + i, 0)
        self.assertEqual(tracker.snapshot()["state"], "down")

    def test_gap_of_five_seconds_is_covered(self):
        tracker, ts = run((20, 0), (5, S.NO_SIGNAL))
        tracker.update(ts + 5, S.NO_SIGNAL)
        self.assertEqual(tracker.snapshot()["state"], "down")

    def test_unmeasured_second_is_not_good(self):
        tracker, ts = run((20, 0), (12, S.NO_SIGNAL), (9, 0), (1, None), (9, 0))
        self.assertEqual(tracker.snapshot()["state"], "down")

    def test_clock_going_back_is_ignored(self):
        tracker, ts = run((20, 0))
        tracker.update(ts - 3, S.NO_SIGNAL)
        self.assertEqual((tracker.at, tracker.samples, tracker.flags), (ts, 20, 0))

    def test_snapshot_fields(self):
        tracker, ts = run((12, 0), (3, S.ERRORED), (2, S.PARTIAL))
        snap = tracker.snapshot()
        self.assertEqual({k: snap[k] for k in ("v", "state", "since", "flags", "severe_s", "good_s", "errored_60s",
                                                "partial_since", "samples", "errored_since")},
                         {"v": 1, "state": "up", "since": 1000.0, "flags": S.PARTIAL, "severe_s": 0, "good_s": 17,
                          "errored_60s": 3, "partial_since": 1015.0, "samples": 17, "errored_since": 1012.0})
        run((60, 0), tracker=tracker)
        snap = tracker.snapshot()
        self.assertEqual((snap["errored_60s"], snap["partial_since"], snap["errored_since"]), (0, None, None))


def period(start, end, severe, unknown=()):
    return S.down_periods(severe, start, end, unknown)


class History(unittest.TestCase):
    def test_boundaries_from_intervals(self):
        for n, count in ((9, 0), (10, 1), (11, 1)):
            self.assertEqual(len(period(0, 100, [(20, 20 + n, S.NO_SIGNAL)])), count, n)
        for gap, count in ((9, 1), (10, 2)):
            got = period(0, 100, [(10, 25, S.NO_SIGNAL), (25 + gap, 40 + gap, S.NO_AUDIO)])
            self.assertEqual(len(got), count, gap)
        one = period(0, 100, [(10, 25, S.NO_SIGNAL), (34, 49, S.NO_AUDIO)])[0]
        self.assertEqual((one["start"], one["end"], one["down_s"], one["flags"], one["ongoing"]),
                         (10, 49, 39, S.NO_SIGNAL | S.NO_AUDIO, False))

    def test_adjacent_intervals_with_other_causes_add_up(self):
        self.assertEqual(len(period(0, 100, [(10, 16, S.NO_PAT), (16, 20, S.NO_VIDEO)])), 1)

    def test_unknown_is_not_down_and_does_not_start_down(self):
        self.assertEqual(period(0, 100, [(10, 26, S.NO_SIGNAL)], [(16, 20)]), [])
        one = period(0, 100, [(10, 30, S.NO_SIGNAL), (50, 60, S.NO_SIGNAL)], [(30, 50)])
        self.assertEqual(len(one), 1)
        self.assertEqual((one[0]["down_s"], one[0]["pieces"]), (30, [(10, 30), (50, 60)]))

    def test_still_down_at_the_end(self):
        got = period(0, 100, [(80, 95, S.NO_SIGNAL)])[0]
        self.assertEqual((got["end"], got["down_s"], got["ongoing"]), (100, 20, True))

    def test_live_and_history_agree(self):
        parts = ((20, 0), (12, S.NO_SIGNAL), (5, 0), (7, S.NO_PAT), (30, 0), (9, S.NO_AUDIO), (15, 0))
        samples, ts, tracker, ends = [], 0.0, S.ServiceTracker(), []
        for n, flags in parts:
            for _ in range(n):
                ts += 1.0
                samples.append((ts, flags))
                tracker.update(ts, flags)
                ends.append(tracker.snapshot()["state"])
        severe = [(a, b, f) for a, b, f in S.segments(samples) if S.is_severe(f)]
        got = period(0, ts, severe)
        self.assertEqual([(p["start"], p["end"]) for p in got], [(20.0, 44.0)])
        self.assertEqual(ends[29], "down")
        self.assertEqual(tracker.snapshot()["since"], 44.0)

    def test_segments_mark_gaps(self):
        self.assertEqual(list(S.segments([(1.0, 0), (2.0, 0), (20.0, 1), (20.0, 1)])),
                         [(0.0, 1.0, 0), (1.0, 2.0, 0), (2.0, 19.0, None), (19.0, 20.0, 1)])

    def days_add_up(self, zone, days):
        tz = ZoneInfo(zone)
        edges = [datetime(*day, tzinfo=tz).timestamp() for day in days]
        severe = [(edge - 4, edge + 8, S.NO_SIGNAL) for edge in edges]          # across every midnight
        severe.append((edges[1] + 3600, edges[1] + 9000, S.NO_AUDIO))
        got = period(edges[0] - 60, edges[-1] + 60, severe, [(edges[1] + 4000, edges[1] + 4100)])
        total = S.down_seconds(got, edges[0], edges[-1])
        by_day = [S.down_seconds(got, a, b) for a, b in zip(edges, edges[1:])]
        self.assertAlmostEqual(sum(by_day), total)
        self.assertGreater(total, 5000)
        return [b - a for a, b in zip(edges, edges[1:])], by_day

    def test_midnight(self):
        lengths, by_day = self.days_add_up("UTC", [(2026, 3, 1), (2026, 3, 2), (2026, 3, 3)])
        self.assertEqual(by_day[0], 8 + 4)          # 8 s after its first midnight, 4 s before the next

    def test_days_of_23_and_25_hours(self):
        for days, hours in (([(2026, 3, 7), (2026, 3, 8), (2026, 3, 9)], [24, 23]),
                            ([(2026, 10, 31), (2026, 11, 1), (2026, 11, 2)], [24, 25])):
            lengths, _ = self.days_add_up("America/New_York", days)
            self.assertEqual([length / 3600 for length in lengths], hours)


if __name__ == "__main__":
    unittest.main()
