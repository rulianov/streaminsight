"""Cycle 21 W1: shared alignment (streamscope.framealign) against synthetic media with exact ground truth.

Media come from gen_media.py (~25 s on a laptop; set C21_MEDIA=<dir> to reuse a generated set).
Acceptance (design section 2.2): >= 99.5 % exact pairs on off37, dropdup, res270, colour, crf40, interlaced, static,
outage, fps25 (opt-in), half15; crop and letterbox >= 99 % outside the scrolling segment with every wrong pair of that
segment flagged low; no wrong pair reported with high confidence in any case.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_media import FRAME_BYTES, H, W, generate  # noqa: E402

from streamscope import alignment, framealign, pq  # noqa: E402

EXACT_CASES = ("off37", "dropdup", "res270", "colour", "crf40", "interlaced", "static", "outage", "fps25", "half15")
SCROLL_CASES = ("crop", "letterbox")


def tools() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return "libx264" in encoders


@unittest.skipUnless(tools(), "FFmpeg with libx264 is required")
class SyntheticAlignment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = None
        if os.environ.get("C21_MEDIA"):
            cls.media = Path(os.environ["C21_MEDIA"])
        else:
            cls.temporary = tempfile.TemporaryDirectory()
            cls.media = Path(cls.temporary.name)
        cls.truth = generate(cls.media)
        cls.scroll_start = json.loads((cls.media / "truth.json").read_text())["_scroll_start"]
        cls.raw = np.memmap(cls.media / "base360.yuv", dtype=np.uint8, mode="r").reshape(-1, FRAME_BYTES)
        cls.cache = cls.media / "cache"
        cls.sides, cls.sigs, cls.results, cls.seconds = {}, {}, {}, {}
        for name in ["ref", *EXACT_CASES, *SCROLL_CASES]:
            side = pq._side({"path": str(cls.media / f"{name}.ts"), "stream": 0, "scan": "auto"}, name)
            cls.sides[name] = side
            cls.sigs[name] = framealign.signatures(cls.media / f"{name}.ts", 0, mode="pq", scan=side,
                                                   cache_dir=cls.cache)
        for name in [*EXACT_CASES, *SCROLL_CASES]:
            started = time.time()
            cls.results[name] = framealign.align(cls.sigs["ref"], cls.sigs[name],
                                                 allow_rate_conversion=name == "fps25")
            cls.seconds[name] = time.time() - started

    @classmethod
    def tearDownClass(cls):
        if cls.temporary:
            cls.temporary.cleanup()

    def same(self, a: int, b: int) -> bool:
        if a == b:
            return True
        luma = lambda k: self.raw[k, : W * H].astype(np.float32)
        return float(np.mean((luma(a) - luma(b)) ** 2)) < 2.0  # visually identical (black, bars, repeats)

    def score(self, name: str):
        result, truth = self.results[name], self.truth[name]
        field = 2 if self.sides[name]["interlaced"] else 1
        rows = []
        for i, (r, d) in enumerate(zip(result.ref_frames, result.dis_frames)):
            want = truth[min(d // field, len(truth) - 1)]
            rows.append((d // field, r == want, self.same(r, want), result.pair_low[i], result.pair_ambiguous[i]))
        return rows

    def test_exact_cases(self):
        for name in EXACT_CASES:
            with self.subTest(name):
                rows = self.score(name)
                exact = sum(row[1] for row in rows) / len(rows)
                self.assertGreaterEqual(exact, .995, f"{name}: {exact:.4f} exact")
                self.assertGreaterEqual(len(rows), len(self.truth[name]) - 2)

    def test_crop_and_letterbox(self):
        for name in SCROLL_CASES:
            with self.subTest(name):
                rows = self.score(name)
                outside = [row for row in rows if self.truth[name][min(row[0], len(self.truth[name]) - 1)] < self.scroll_start]
                self.assertGreaterEqual(sum(row[1] for row in outside) / len(outside), .99)
                wrong_unflagged = [row for row in rows if not row[2] and not row[3]]
                self.assertEqual(wrong_unflagged, [], f"{name}: wrong pairs not flagged low")
                self.assertNotEqual(self.results[name].confidence, "high")
        self.assertTrue(self.results["crop"].registration and self.results["crop"].registration["applied"])
        self.assertAlmostEqual(self.results["crop"].registration["scale"], .9, delta=.03)

    def test_no_wrong_pair_with_high_confidence(self):
        for name in [*EXACT_CASES, *SCROLL_CASES]:
            with self.subTest(name):
                bad = [row for row in self.score(name) if not row[2] and not row[3] and not row[4]]
                self.assertEqual(bad, [])

    def test_events(self):
        events = lambda name: [(e["output_frame"], e["kind"], e["frames"]) for e in self.results[name].events]
        dropdup = events("dropdup")
        self.assertEqual([(e[1], e[2]) for e in dropdup], [("missing", 5), ("repeated", 3), ("missing", 1)])
        self.assertEqual((dropdup[0][0], dropdup[2][0]), (300, 1500))
        self.assertIn(dropdup[1][0], (1200, 1201, 1202))  # inside the triple repeat: identical pictures
        self.assertEqual(events("outage"), [(600, "jump", 90)])
        for name in ("off37", "res270", "colour", "interlaced", "static", "fps25"):
            self.assertEqual(events(name), [], name)

    def test_rate_conversion_is_opt_in(self):
        with self.assertRaisesRegex(ValueError, "integer multiples"):
            framealign.align(self.sigs["ref"], self.sigs["fps25"])
        self.assertIsNotNone(self.results["fps25"].rate_conversion)
        self.assertIsNone(self.results["half15"].rate_conversion)

    def test_v1_keys_and_v2_fields(self):
        data = pq.align({"sig": self.sigs["ref"]}, {"sig": self.sigs["dropdup"]}, None)
        for key in ("rate", "ref_step", "dis_step", "phase", "lag", "similarity", "separation", "manual", "offset_s",
                    "events", "outside_reference", "ref_frames", "dis_frames"):
            self.assertIn(key, data)
        for key in ("version", "method", "confidence", "registration", "segments", "low_pairs", "rate_conversion",
                    "audio_offset_s"):
            self.assertIn(key, data)
        self.assertEqual(data["version"], 2)
        json.dumps({k: v for k, v in data.items()})

    def test_anchors_pin_the_path(self):
        # Pin output picture 900 of off37 to a wrong reference picture: the path must pass through it.
        result = framealign.align(self.sigs["ref"], self.sigs["off37"], anchors=[(900, 900 + 37 + 4)])
        pairs = dict(zip(result.dis_frames, result.ref_frames))
        self.assertEqual(pairs[900], 941)
        self.assertEqual(pairs[100], 137)  # far from the anchor the content decides again
        self.assertEqual(pairs[1700], 1737)

    def test_determinism(self):
        again = framealign.align(self.sigs["ref"], self.sigs["dropdup"])
        self.assertEqual(again.ref_frames, self.results["dropdup"].ref_frames)
        self.assertEqual(again.dis_frames, self.results["dropdup"].dis_frames)

    def test_runtime(self):
        # Today's PQ alignment took 1.8-4.6 s per 60 s output on this class of laptop (features + alignment).
        for name, seconds in self.seconds.items():
            self.assertLess(seconds, 2.0, name)

    def test_inspector_job(self):
        cache = self.media / "insp-cache"
        params = {"a": str(self.media / "ref.ts"), "b": str(self.media / "dropdup.ts"), "as": 0, "bs": 0,
                  "search_s": 60, "cache_dir": str(cache)}
        result = alignment.align(params, lambda v: None)
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["offset_frames"], -15)  # dominant segment: B frame = A frame - 15 (after 5 lost)
        self.assertTrue(result["reliable"], result)
        self.assertEqual(result["confidence"], "high")
        self.assertEqual([row[2] for row in result["map"]], [-10, -15, -12, -13])
        self.assertEqual(result["map"][0][:2], [0, 299])
        for key in ("reliable", "reason", "offset_frames", "offset_seconds", "similarity", "separation",
                    "confirmations", "overlap_frames", "fps", "a_frames", "b_frames", "a", "b", "as", "bs",
                    "segments", "events", "map"):
            self.assertIn(key, result)
        with self.assertRaisesRegex(ValueError, "matching frame rates"):
            alignment.align({**params, "b": str(self.media / "fps25.ts")}, lambda v: None)
        converted = alignment.align({**params, "b": str(self.media / "fps25.ts"), "allow_rate_conversion": True},
                                    lambda v: None)
        self.assertTrue(converted["rate_conversion"])

    @unittest.skipUnless(" libvmaf " in subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True,
                                                       text=True).stdout, "libvmaf is required")
    def test_pq_run_progress_bands_and_frame_fields(self):
        seen, marks = [], []
        original = framealign.signatures

        def spy(*args, **kwargs):
            result = original(*args, **kwargs)
            marks.append(seen[-1] if seen else None)
            return result

        framealign.signatures = spy
        try:
            with tempfile.TemporaryDirectory() as work:
                result = pq.run({"model": "hd", "reference": {"path": str(self.media / "ref.ts"), "stream": 0},
                                 "output": {"path": str(self.media / "outage.ts"), "stream": 0},
                                 "max_duration_s": 30, "threads": 4, "work_dir": work,
                                 "cache_dir": str(self.cache)}, seen.append)
        finally:
            framealign.signatures = original
        self.assertAlmostEqual(marks[0], .25)
        self.assertAlmostEqual(marks[1], .40)
        self.assertIn(.45, seen)
        self.assertEqual(seen, sorted(seen))
        frames = result["frames"]
        for key in ("similarity", "ref_pts", "out_pts", "ref_field", "out_field"):
            self.assertEqual(len(frames[key]), len(frames["vmaf"]), key)
        self.assertTrue(all(b > a for a, b in zip(frames["t"], frames["t"][1:])))
        self.assertEqual(result["alignment"]["version"], 2)
        self.assertEqual([e["kind"] for e in result["alignment"]["events"]], ["jump"])
        self.assertIsNone(frames["ref_field"][0])


@unittest.skipUnless(tools(), "FFmpeg with libx264 is required")
class PeriodicAlignment(unittest.TestCase):
    """Clean, regularly moving content (testsrc2, testsrc, moving bars, a slow pan) with single and multiple drops/dups.

    Before the fix the lag switch was not placed (or was placed at the first picture) because 1 - similarity of the
    neighbouring lag is only ~3e-4 per picture there: every pair before (or after) the drop was one picture off with
    VMAF 30-50 and the pairs were reported as merely ambiguous. Set C21P_MEDIA=<dir> to reuse a generated set.
    """
    CLEAN = ("testsrc2", "testsrc", "barsmove")

    @classmethod
    def setUpClass(cls):
        from gen_media import generate_periodic
        cls.temporary = None
        if os.environ.get("C21P_MEDIA"):
            cls.media = Path(os.environ["C21P_MEDIA"])
        else:
            cls.temporary = tempfile.TemporaryDirectory()
            cls.media = Path(cls.temporary.name)
        cls.truth = generate_periodic(cls.media)
        cache = cls.media / "cache"
        sig = lambda name: framealign.signatures(cls.media / f"{name}.ts", 0, mode="pq", scan={"interlaced": False},
                                                 cache_dir=cache)
        refs = {}
        cls.results = {}
        for name in cls.truth:
            source = name.split("_")[0]
            refs.setdefault(source, sig(f"{source}_ref"))
            cls.results[name] = framealign.align(refs[source], sig(name))

    @classmethod
    def tearDownClass(cls):
        if cls.temporary:
            cls.temporary.cleanup()

    def rows(self, name):
        result, truth = self.results[name], self.truth[name]
        return [(d, r == truth[d], result.pair_low[i] or result.pair_ambiguous[i])
                for i, (r, d) in enumerate(zip(result.ref_frames, result.dis_frames))]

    def switches(self, name):
        truth = self.truth[name]
        lags = [r - d for d, r in enumerate(truth)]
        return [(d, "missing" if lags[d] > lags[d - 1] else "repeated", abs(lags[d] - lags[d - 1]))
                for d in range(1, len(lags)) if lags[d] != lags[d - 1]]

    def test_clean_content_exact_with_events_at_the_drop(self):
        for name in self.truth:
            if name.split("_")[0] not in self.CLEAN:
                continue
            with self.subTest(name):
                rows = self.rows(name)
                exact = sum(row[1] for row in rows) / len(rows)
                self.assertGreaterEqual(exact, .995, f"{name}: {exact:.4f} exact")
                before = [row for row in rows if row[0] < self.switches(name)[0][0]]
                self.assertTrue(all(row[1] for row in before), f"{name}: pairs before the first drop are off")
                events = [(e["output_frame"], e["kind"], e["frames"]) for e in self.results[name].events]
                self.assertEqual(events, self.switches(name))

    def test_no_wrong_pair_unflagged(self):
        for name in self.truth:
            with self.subTest(name):
                bad = [row for row in self.rows(name) if not row[1] and not row[2]]
                self.assertEqual(bad, [])

    def test_slow_pan_events_only_at_true_positions(self):
        # 2 px per picture at 640 is 0.1 px in the 32x18 feature: the low-detail half of the pan is truly ambiguous
        # (flagged above); a reported drop or repeat must still be a real one.
        for name in self.truth:
            if not name.startswith("pan_"):
                continue
            with self.subTest(name):
                true = {(d, kind) for d, kind, _ in self.switches(name)}
                for event in self.results[name].events:
                    self.assertIn((event["output_frame"], event["kind"]), true)
        self.assertEqual([e["output_frame"] for e in self.results["pan_drop1"].events], [300])


class Timeline(unittest.TestCase):
    def test_pts_reset_gives_a_monotonic_timeline(self):
        pts = np.concatenate([10 + np.arange(600) / 29.97, 1.4 + np.arange(600) / 29.97])
        times, starts = framealign.monotonic_timeline(pts)
        self.assertEqual(starts, [600])
        self.assertTrue(np.all(np.diff(times) > 0))
        self.assertAlmostEqual(times[600] - times[599], 1 / 29.97, places=4)
        self.assertEqual(times[0], 0)

    def test_pq_frames_time_never_negative_after_reset(self):
        rng = np.random.default_rng(3)
        texture = rng.integers(0, 255, (60, 6000)).astype(np.uint8)
        frames = np.stack([texture[i % 20:i % 20 + 27, i * 4:i * 4 + 48] for i in range(1200)])
        pts = np.concatenate([30 + np.arange(600) / 30, 2 + np.arange(600) / 30])
        out = framealign.Signatures.from_frames(frames.reshape(1200, -1), 48, 27, pts)
        ref = framealign.Signatures.from_frames(frames.reshape(1200, -1), 48, 27, np.arange(1200) / 30)
        result = framealign.align(ref, out)
        t = out.times[result.dis_frames] - out.times[0]
        self.assertTrue(np.all(np.diff(t) > 0))
        self.assertEqual(result.dis_frames, result.ref_frames)
        self.assertEqual([e["kind"] for e in result.events], ["discontinuity"])


if __name__ == "__main__":
    unittest.main()
