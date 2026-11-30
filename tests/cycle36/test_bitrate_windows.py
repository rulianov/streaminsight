"""Cycle 36: 1 s PCR windows, per-PID min/avg/max and graphs.bitrate (docs/design/cycle36-ts-bitrate-components.md).

Run: PYTHONPATH=src python -m pytest tests/cycle36/test_bitrate_windows.py
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from streamscope.analyzer import TsAnalyzer, analyze_file

from .synth_ts import AAC, H264, PCR_PID, PRIVATE, SCTE35, Program, build

BITS = 188 * 8
RATE = 2000          # slots per second
VIDEO, AUDIO, DATA = 0x100, 0x101, 0x120


def steady(i: int):
    """Video on every 4th slot, audio on every 20th + 2 (periodic, so every 1 s window is identical)."""
    if i % 4 == 0:
        return VIDEO
    if i % 20 == 2:
        return AUDIO
    return None


def analyze(built) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "synth.ts"
        built.write(path)
        return analyze_file(path)


def run(built) -> TsAnalyzer:
    analyzer = TsAnalyzer(keep_history=True)
    for packet in built:
        analyzer.feed_packet(packet)
    analyzer.finish()
    return analyzer


def window_slots(built, pid: int, start: int, end: int) -> int:
    """Packets of `pid` in slots (start, end]: the PCR packet at `end` closes the window."""
    return sum(1 for s in built.slots.get(pid, []) if start < s <= end)


class ConstantRate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.built = build(10, steady)
        cls.result = analyze(cls.built)
        cls.pids = {row["pid"]: row for row in cls.result["pids"]}

    def test_version_and_ts_range(self):
        self.assertEqual(self.result["analyzer_version"], 7)
        self.assertIsNotNone(self.result["ts_bitrate_min_bps"])
        self.assertLessEqual(self.result["ts_bitrate_min_bps"], round(self.result["ts_bitrate_bps"]))
        self.assertGreaterEqual(self.result["ts_bitrate_max_bps"], round(self.result["ts_bitrate_bps"]))
        # 2000 slots/s x 1504 bit
        self.assertAlmostEqual(self.result["ts_bitrate_min_bps"], RATE * BITS, delta=BITS)

    def test_constant_pid_min_avg_max_agree(self):
        row = self.pids[VIDEO]
        self.assertLessEqual(row["bitrate_min_bps"], row["bitrate_bps"] + BITS)
        self.assertLessEqual(row["bitrate_bps"], row["bitrate_max_bps"] + BITS)
        self.assertLessEqual(row["bitrate_min_bps"], row["bitrate_max_bps"])
        self.assertAlmostEqual(row["bitrate_min_bps"], row["bitrate_max_bps"], delta=BITS)
        # 500 video slots/s minus the 100 taken by the PCR slots (every 20th slot is a multiple of 4)
        self.assertAlmostEqual(row["bitrate_bps"], 400 * BITS, delta=BITS * 2)

    def test_existing_fields_unchanged(self):
        duration = self.result["duration_s"]
        self.assertAlmostEqual(self.result["ts_bitrate_bps"], (self.built.slots[PCR_PID][-1]) * BITS / duration, delta=1)
        for row in self.result["pids"]:
            self.assertEqual(row["bitrate_bps"], round(row["packets"] * BITS / duration))
        for key in ("pcr_accuracy", "pcr_interval", "buffers", "duration_s"):
            self.assertIn(key, self.result["graphs"])

    def test_window_sums_equal_ground_truth(self):
        analyzer = run(self.built)
        windows = analyzer._windows()
        self.assertEqual(len(windows), 9)           # PCR at slot 0, closes at 2000 ... 18000; the rest is the tail
        for k, (first, seconds, counts) in enumerate(windows):
            self.assertEqual(first, RATE * k)
            self.assertAlmostEqual(seconds, 1.0, places=6)
            for pid in (VIDEO, AUDIO, 0x1FFF, PCR_PID, 0):
                self.assertEqual(counts.get(pid, 0), window_slots(self.built, pid, RATE * k, RATE * (k + 1)), (k, pid))
        for pid in (VIDEO, AUDIO, 0x1FFF):
            total = sum(c.get(pid, 0) for _, _, c in windows)
            self.assertEqual(total, window_slots(self.built, pid, 0, RATE * 9))
            self.assertLessEqual(total, analyzer.pid_packets[pid])
        self.assertEqual(analyzer._win_marks[-1][2], 2)   # tail closed as partial
        self.assertEqual(self.result["graphs"]["bitrate"]["partial_windows"], 1)

    def test_series_shape_and_order(self):
        b = self.result["graphs"]["bitrate"]
        self.assertEqual((b["windows"], b["step"], b["window_s"], b["pcr_pid"]), (9, 1, 1.0, PCR_PID))
        self.assertEqual(len(b["x"]), 9)
        self.assertEqual(b["x"][:3], [0.0, 1.0, 2.0])
        self.assertNotIn("min", b["ts"])
        for item in [b["ts"], *b["kinds"], *b["pids"]]:
            self.assertEqual(len(item["mean"]), 9)
            self.assertLessEqual(item["min_bps"], item["max_bps"])
        self.assertEqual([k["key"] for k in b["kinds"]], ["video", "audio", "psi", "pcr", "null"])
        self.assertEqual(b["programs"], [])
        self.assertIsNone(b["other"])
        self.assertEqual(b["ts"]["avg_bps"], round(self.result["ts_bitrate_bps"]))
        # kinds add up to the TS total in every window
        for k in range(9):
            self.assertAlmostEqual(sum(item["mean"][k] for item in b["kinds"]), b["ts"]["mean"][k], delta=len(b["kinds"]))

    def test_min_le_avg_le_max_for_groups(self):
        b = self.result["graphs"]["bitrate"]
        for item in [b["ts"], *b["kinds"], *b["pids"]]:
            self.assertLessEqual(item["min_bps"], item["avg_bps"] + BITS * 2)
            self.assertLessEqual(item["avg_bps"], item["max_bps"] + BITS * 2)


class Burst(unittest.TestCase):
    def test_burst_gives_max_and_zero_min(self):
        def plan(i):
            if 6000 < i <= 8000 and i % 4 == 1:       # DATA only in seconds 3 to 4 (windows 3)
                return DATA
            return steady(i)
        built = build(10, plan, programs=[Program(1, 0x1000, PCR_PID, [(H264, VIDEO), (AAC, AUDIO), (PRIVATE, DATA)])])
        result = analyze(built)
        row = {r["pid"]: r for r in result["pids"]}[DATA]
        in_window = window_slots(built, DATA, 6000, 8000)
        self.assertEqual(row["bitrate_min_bps"], 0)
        self.assertEqual(row["bitrate_max_bps"], round(in_window * BITS))
        self.assertGreater(row["bitrate_max_bps"], row["bitrate_bps"])
        self.assertGreater(row["bitrate_bps"], row["bitrate_min_bps"])
        series = next(p for p in result["graphs"]["bitrate"]["pids"] if p["pid"] == DATA)
        self.assertEqual(series["mean"].index(max(series["mean"])), 3)
        self.assertEqual(series["mean"].count(0), 8)
        # the stream is null-filled to a constant rate, so the total does not move while DATA bursts
        self.assertAlmostEqual(result["ts_bitrate_max_bps"], result["ts_bitrate_min_bps"], delta=BITS)
        null = next(k for k in result["graphs"]["bitrate"]["kinds"] if k["key"] == "null")
        self.assertLess(null["min_bps"], null["max_bps"])


class Discontinuity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # PCR jumps 10 s forward at slot 7000: window (6000, 7000] is cut short, new windows start at 7000
        cls.built = build(10, steady, jumps=((7000, 27_000_000 * 10),))
        cls.analyzer = run(cls.built)
        cls.result = analyze(cls.built)

    def test_no_window_spans_the_jump(self):
        windows = self.analyzer._windows()
        self.assertEqual([w[0] for w in windows], [0, 2000, 4000, 7000, 9000, 11000, 13000, 15000, 17000])
        for _, seconds, _ in windows:
            self.assertAlmostEqual(seconds, 1.0, delta=0.04)
        # the packets of the cut window (6000, 7000] and of the tail (19000, ...) are in no complete window
        total = sum(c.get(VIDEO, 0) for _, _, c in windows)
        self.assertEqual(total, window_slots(self.built, VIDEO, 0, 6000) + window_slots(self.built, VIDEO, 7000, 19000))

    def test_partial_windows_counted_and_excluded_from_min_max(self):
        b = self.result["graphs"]["bitrate"]
        self.assertEqual(b["windows"], 9)
        self.assertEqual(b["partial_windows"], 2)       # the cut window and the tail
        self.assertAlmostEqual(b["covered_s"], 9.0, delta=0.4)
        # a half window would show as a low min if it were included
        self.assertAlmostEqual(b["ts"]["min_bps"], b["ts"]["max_bps"], delta=BITS)
        self.assertAlmostEqual(b["ts"]["min_bps"], RATE * BITS, delta=BITS)


class EdgeCases(unittest.TestCase):
    def test_capture_shorter_than_one_second(self):
        result = analyze(build(0.5, steady))
        self.assertEqual(result["analyzer_version"], 7)
        self.assertIsNone(result["ts_bitrate_min_bps"])
        self.assertIsNone(result["ts_bitrate_max_bps"])
        b = result["graphs"]["bitrate"]
        self.assertEqual((b["windows"], b["x"], b["ts"]["mean"]), (0, [], []))
        self.assertIsNone(b["ts"]["min_bps"])
        for row in result["pids"]:
            self.assertIsNone(row["bitrate_min_bps"])
            self.assertIsNone(row["bitrate_max_bps"])
            self.assertIsNotNone(row["bitrate_bps"])

    def test_no_pcr(self):
        result = analyze(build(3, steady, with_pcr=False))
        self.assertNotIn("bitrate", result["graphs"])
        self.assertIsNone(result["ts_bitrate_min_bps"])
        for row in result["pids"]:
            self.assertIsNone(row["bitrate_min_bps"])
            self.assertIsNone(row["bitrate_max_bps"])

    def test_pcr_packet_closes_its_window(self):
        built = build(4, steady)
        windows = run(built)._windows()
        # the PCR packet at slot 2000 is counted in window 0, the one at slot 0 in none
        self.assertEqual(windows[0][2][PCR_PID], len([s for s in built.slots[PCR_PID] if 0 < s <= 2000]))
        self.assertEqual(sum(c.get(PCR_PID, 0) for _, _, c in windows), len([s for s in built.slots[PCR_PID] if 0 < s <= 2000 * len(windows)]))

    def test_advertised_pid_without_packets_is_zero(self):
        built = build(5, steady, programs=[Program(1, 0x1000, PCR_PID, [(H264, VIDEO), (AAC, AUDIO), (PRIVATE, 0x130)])])
        row = {r["pid"]: r for r in analyze(built)["pids"]}[0x130]
        self.assertEqual((row["packets"], row["bitrate_min_bps"], row["bitrate_bps"], row["bitrate_max_bps"]), (0, 0, 0, 0))


class Groups(unittest.TestCase):
    def test_group_min_max_are_of_the_summed_series(self):
        # video A active in even windows, video B in odd ones, same rate: each alone has min 0, together they are constant
        def plan(i):
            window = (i - 1) // RATE
            if i % 4 == 1:
                return 0x110 if window % 2 == 0 else 0x111
            return None
        built = build(9, plan, programs=[Program(1, 0x1000, PCR_PID, [(H264, 0x110), (H264, 0x111)])])
        b = analyze(built)["graphs"]["bitrate"]
        pids = {p["pid"]: p for p in b["pids"]}
        self.assertEqual((pids[0x110]["min_bps"], pids[0x111]["min_bps"]), (0, 0))
        video = next(k for k in b["kinds"] if k["key"] == "video")
        self.assertGreater(video["min_bps"], 0)
        self.assertEqual(video["min_bps"], video["max_bps"])
        self.assertGreater(video["min_bps"], pids[0x110]["min_bps"] + pids[0x111]["min_bps"])

    def test_mpts_programs(self):
        programs = [Program(1, 0x1000, 0x1FF, [(H264, 0x100), (AAC, 0x101)]),
                    Program(2, 0x1001, 0x2FF, [(H264, 0x200), (AAC, 0x201)])]

        def plan(i):
            return [0x100, 0x101, 0x200, 0x201, None][i % 5]
        result = analyze(build(8, plan, programs=programs))
        b = result["graphs"]["bitrate"]
        self.assertEqual([p["key"] for p in b["programs"]], ["p1", "p2", "shared"])
        pids = {p["pid"]: p for p in b["pids"]}
        for program, members in zip(b["programs"], ([0x100, 0x101, 0x1000, 0x1FF], [0x200, 0x201, 0x1001, 0x2FF])):
            self.assertEqual(sorted(program["pids"]), sorted(members))
            for k in range(len(program["mean"])):
                self.assertAlmostEqual(program["mean"][k], sum(pids[p]["mean"][k] for p in members if p in pids), delta=len(members))
        shared = b["programs"][2]
        self.assertIn(0, shared["pids"])
        self.assertIn(0x1FFF, shared["pids"])
        for k in range(b["windows"]):
            self.assertAlmostEqual(sum(p["mean"][k] for p in b["programs"]), b["ts"]["mean"][k], delta=4)

    def test_twenty_pids_top_sixteen_and_other(self):
        pids = list(range(0x100, 0x114))
        programs = [Program(1, 0x1000, PCR_PID, [(PRIVATE, pid) for pid in pids])]

        def plan(i):
            # PID k gets (k+1) shares of 210 slots so that all 20 differ in rate
            slot = i % 210
            total = 0
            for k, pid in enumerate(pids):
                total += k + 1
                if slot < total:
                    return pid
            return None
        built = build(6, plan, programs=programs)
        result = analyze(built)
        b = result["graphs"]["bitrate"]
        self.assertEqual(len(b["pids"]), 16)
        top = [p["pid"] for p in b["pids"]]
        self.assertEqual(top[0], 0x113)          # largest share first
        other = b["other"]
        self.assertEqual(len(other["pids"]), len(set(result_pids(result)) - set(top)))
        windows = run(built)._windows()
        for k, (_, seconds, counts) in enumerate(windows):
            expected = sum(counts.get(pid, 0) for pid in other["pids"]) * BITS / seconds
            self.assertGreater(expected, 0)
            self.assertAlmostEqual(other["mean"][k], expected, delta=1)
        self.assertEqual(sorted(top + other["pids"]), sorted(result_pids(result)))


def result_pids(result):
    return [row["pid"] for row in result["pids"] if row["packets"]]


class Decimation(unittest.TestCase):
    def test_3600_windows_are_bucketed_to_600(self):
        # 40 slots/s, PCR every 4th slot (10 PCR/s), video on every other slot: a 1 h capture of 144k packets
        def plan(i):
            return VIDEO if i % 2 == 1 else None
        built = build(3600.5, plan, rate_pps=40, pcr_every=4)
        analyzer = run(built)
        b = analyzer.graphs()["bitrate"]
        self.assertEqual((b["windows"], b["step"]), (3600, 6))
        for item in [b["ts"], *b["kinds"], *b["pids"]]:
            self.assertEqual(len(item["mean"]), 600)
            self.assertEqual(len(item["min"]), 600)
            self.assertEqual(len(item["max"]), 600)
            self.assertTrue(all(lo <= m <= hi for lo, m, hi in zip(item["min"], item["mean"], item["max"])))
        self.assertEqual(len(b["x"]), 600)
        windows = analyzer._windows()
        video = next(p for p in b["pids"] if p["pid"] == VIDEO)
        bits = sum(c.get(VIDEO, 0) for _, _, c in windows[:6]) * BITS
        self.assertEqual(video["mean"][0], round(bits / sum(w[1] for w in windows[:6])))
        self.assertLess(len(json.dumps(b)), 500_000)


if __name__ == "__main__":
    unittest.main()
