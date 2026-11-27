"""Cycle 35: fixed-overlay detection, excluded regions (validation, masking), job field and result keys.

Design: docs/design/cycle35-vmaf-low-range.md (6.1, 6.2, "Implemented").
Run: PYTHONPATH=src python -m unittest tests.cycle35.test_overlay
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from streamscope import pq, pq_jobs  # noqa: E402
from streamscope.pq_jobs import PqJobs, exclude_regions  # noqa: E402


def picture(rng, width, height, depth=8):
    """Smooth gradient plus fine texture, planar 4:2:0 luma-first, little-endian words for 10 bit."""
    yy, xx = np.mgrid[0:height, 0:width]
    luma = 60 + 100 * (xx / width) + 40 * np.sin(yy / 23.0) + rng.normal(0, 6, (height, width))
    return np.clip(luma, 16, 235)


def pack(luma, depth=8):
    height, width = luma.shape
    chroma = np.full((height // 2, width // 2), 128.0)
    planes = [luma, chroma, chroma]
    if depth == 10:
        return b"".join((np.clip(p * 4, 0, 1023).astype("<u2")).tobytes() for p in planes)
    return b"".join(np.clip(p, 0, 255).astype("u1").tobytes() for p in planes)


def pairs(count, width, height, depth=8, box=None, mover=False, seed=1):
    rng = np.random.default_rng(seed)
    out = []
    for n in range(count):
        ref = picture(rng, width, height)
        dis = ref + rng.normal(0, 1.5, ref.shape)          # near-transparent coding noise
        if box:
            x, y, w, h = box
            dis[y:y + h, x:x + w] = 16                      # opaque black box
            digits = rng.integers(0, 2, (h // 8, w // 8)).repeat(8, 0).repeat(8, 1)   # digits change every picture
            dis[y:y + h // 8 * 8, x:x + w // 8 * 8][digits == 1] = 235
        if mover:                                           # a bright patch that sits elsewhere in every picture
            mx, my = int(rng.integers(0, width - 90)), int(rng.integers(0, height - 90))
            dis[my:my + 80, mx:mx + 80] = 235
        out.append((pack(ref, depth), pack(dis, depth)))
    return out


def probe_for(frames, width, height, depth=8):
    probe = pq.OverlayProbe(width, height, 2 if depth == 10 else 1)
    for ref, dis in frames:
        probe.add(ref, dis)
    return probe


class Detection(unittest.TestCase):
    def test_fixed_box_found(self):
        box = (200, 260, 240, 60)
        regions = probe_for(pairs(40, 640, 360, box=box), 640, 360).regions()
        self.assertEqual(len(regions), 1)
        r = regions[0]
        self.assertLessEqual(abs(r["x"] - box[0]), 6)
        self.assertLessEqual(abs(r["y"] - box[1]), 6)
        self.assertLessEqual(abs(r["w"] - box[2]), 10)
        self.assertLessEqual(abs(r["h"] - box[3]), 10)
        self.assertGreater(r["share_of_error"], .9)
        self.assertGreaterEqual(r["coverage_pct"], 90)
        self.assertEqual(r["samples"], 40)

    def test_hd_box_in_reference_coordinates(self):
        box = (720, 920, 480, 68)
        probe = probe_for(pairs(12, 1920, 1080, box=box), 1920, 1080)
        found = pq.overlay_regions(probe.regions(), {"width": 1920, "height": 1080}, {"width": 1920, "height": 1080})
        self.assertEqual(len(found), 1)
        r = found[0]
        self.assertTrue(r["x"] <= box[0] and r["y"] <= box[1] and r["x"] + r["w"] >= box[0] + box[2]
                        and r["y"] + r["h"] >= box[1] + box[3], r)
        self.assertLess(r["w"] * r["h"], 1.15 * box[2] * box[3])

    def test_rectangle_scaled_to_reference_pixels(self):
        probe = probe_for(pairs(12, 640, 360, box=(100, 200, 200, 40)), 640, 360)
        found = pq.overlay_regions(probe.regions(), {"width": 1920, "height": 1080}, {"width": 640, "height": 360})
        self.assertAlmostEqual(found[0]["x"], 300, delta=18)
        self.assertAlmostEqual(found[0]["w"], 600, delta=36)

    def test_ten_bit_samples(self):
        box = (200, 260, 240, 60)
        frames = pairs(12, 640, 360, depth=10, box=box)
        self.assertEqual(len(probe_for(frames, 640, 360, depth=10).regions()), 1)

    def test_no_overlay_none(self):
        self.assertEqual(probe_for(pairs(40, 640, 360), 640, 360).regions(), [])

    def test_identical_pairs_none(self):
        frames = [(r, r) for r, _ in pairs(20, 640, 360)]
        self.assertEqual(probe_for(frames, 640, 360).regions(), [])

    def test_moving_object_not_flagged(self):
        self.assertEqual(probe_for(pairs(60, 640, 360, mover=True), 640, 360).regions(), [])

    def test_too_few_samples_no_verdict(self):
        self.assertEqual(probe_for(pairs(4, 640, 360, box=(200, 260, 240, 60)), 640, 360).regions(), [])

    def test_box_present_in_half_of_pictures_not_flagged(self):
        frames = pairs(40, 640, 360, box=(200, 260, 240, 60))
        clean = pairs(40, 640, 360)
        mixed = [f if i % 2 else c for i, (f, c) in enumerate(zip(frames, clean))]
        self.assertEqual(probe_for(mixed, 640, 360).regions(), [])

    def test_huge_area_is_not_an_overlay(self):
        self.assertEqual(probe_for(pairs(20, 640, 360, box=(0, 0, 640, 200)), 640, 360).regions(), [])


class Masking(unittest.TestCase):
    def test_region_copied_from_reference_all_planes(self):
        width, height = 64, 48
        ref = bytes(range(256)) * (width * height * 3 // 2 // 256 + 1)
        ref = ref[:width * height * 3 // 2]
        dis = bytes(255 - b for b in ref)
        out = pq.mask_output(dis, ref, [(8, 4, 24, 20)], width, height, 1)
        self.assertEqual(len(out), len(dis))
        for offset, pw, ph, div in pq._plane_layout(width, height):
            for row in range(ph):
                for col in range(pw):
                    inside = 8 // div <= col < 24 // div and 4 // div <= row < 20 // div
                    i = offset + row * pw + col
                    self.assertEqual(out[i], ref[i] if inside else dis[i])

    def test_ten_bit_and_no_rects(self):
        width, height = 32, 32
        ref = np.arange(width * height * 3 // 2, dtype="<u2").tobytes()
        dis = (np.arange(width * height * 3 // 2, dtype="<u2")[::-1]).tobytes()
        self.assertIs(pq.mask_output(dis, ref, [], width, height, 2), dis)
        out = np.frombuffer(pq.mask_output(dis, ref, [(0, 0, 32, 4)], width, height, 2), "<u2")
        self.assertTrue((out[:32 * 4] == np.frombuffer(ref, "<u2")[:32 * 4]).all())
        self.assertTrue((out[32 * 4:32 * 32] == np.frombuffer(dis, "<u2")[32 * 4:32 * 32]).all())

    def test_input_not_modified(self):
        ref, dis = bytes(96 * 64 * 3 // 2), bytes([7]) * (96 * 64 * 3 // 2)
        pq.mask_output(dis, ref, [(0, 0, 16, 16)], 96, 64, 1)
        self.assertEqual(dis, bytes([7]) * (96 * 64 * 3 // 2))

    def test_masking_removes_the_overlay_and_the_error(self):
        box = (200, 260, 240, 60)
        frames = pairs(20, 640, 360, box=box)
        ref = {"width": 640, "height": 360}
        rects = pq.compare_rects([{"x": 190, "y": 250, "w": 260, "h": 80}], ref, {"width": 640, "height": 360})
        masked = [(r, pq.mask_output(d, r, rects, 640, 360, 1)) for r, d in frames]
        self.assertEqual(probe_for(masked, 640, 360).regions(), [])

    def test_compare_rects_scaled_even_and_clipped(self):
        ref, compare = {"width": 1920, "height": 1080}, {"width": 960, "height": 540}
        self.assertEqual(pq.compare_rects([{"x": 721, "y": 921, "w": 478, "h": 67}], ref, compare), [(360, 460, 600, 494)])
        self.assertEqual(pq.compare_rects([{"x": 1900, "y": 1070, "w": 20, "h": 10}], ref, compare), [(950, 534, 960, 540)])
        same = {"width": 1920, "height": 1080}
        self.assertEqual(pq.compare_rects([{"x": 721, "y": 921, "w": 478, "h": 67}], ref, same), [(720, 920, 1200, 988)])


class Validation(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(exclude_regions(None), [])
        self.assertEqual(exclude_regions([]), [])

    def test_valid_sorted_and_cleaned(self):
        got = exclude_regions([{"x": 100, "y": 500, "w": 40, "h": 20, "junk": 1}, {"x": 5, "y": 6, "w": 7, "h": 8}], 1920, 1080)
        self.assertEqual(got, [{"x": 5, "y": 6, "w": 7, "h": 8}, {"x": 100, "y": 500, "w": 40, "h": 20}])

    def test_errors(self):
        bad = [("x", "list"), ({"x": 1}, "list"), ([1], "needs x, y, w and h"),
               ([{"x": 1, "y": 2, "w": 3}], "whole numbers"), ([{"x": 1.5, "y": 2, "w": 30, "h": 30}], "whole numbers"),
               ([{"x": True, "y": 2, "w": 30, "h": 30}], "whole numbers"), ([{"x": "1", "y": 2, "w": 30, "h": 30}], "whole numbers"),
               ([{"x": -1, "y": 2, "w": 30, "h": 30}], "x and y >= 0"), ([{"x": 1, "y": 2, "w": 0, "h": 30}], "at least 2"),
               ([{"x": 1800, "y": 2, "w": 300, "h": 30}], "outside"), ([{"x": 0, "y": 1070, "w": 30, "h": 30}], "outside"),
               ([{"x": 0, "y": 0, "w": 1920, "h": 400}], "more than 25 %"),
               ([{"x": i, "y": 0, "w": 4, "h": 4} for i in range(5)], "up to 4")]
        for value, text in bad:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, text):
                exclude_regions(value, 1920, 1080)

    def test_size_unknown_basic_checks_only(self):
        self.assertEqual(len(exclude_regions([{"x": 0, "y": 0, "w": 1920, "h": 1080}])), 1)
        with self.assertRaises(ValueError):
            exclude_regions([{"x": 0, "y": 0, "w": 99999, "h": 4}])


FAKE_PROBE = {"format": "mov", "duration": 10.0, "streams": [{"index": 0, "codec": "h264", "width": 1920,
                                                              "height": 1080, "rate": 25.0}]}


class Idle(PqJobs):
    def _loop(self) -> None:
        pass


class JobField(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = self.root = Path(self.directory.name).resolve()
        for name in ("references", "outputs", "cache"):
            (root / name).mkdir()
        self.ref, self.out = root / "references" / "m.mov", root / "outputs" / "e.mp4"
        for path in (self.ref, self.out):
            path.write_bytes(b"x")
        patcher = mock.patch.object(pq_jobs, "probe", return_value=FAKE_PROBE)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.jobs = Idle(root / "cache", {"PQ references": root / "references", "PQ outputs": root / "outputs"})

    def submit(self, **extra):
        return self.jobs.submit({"reference": {"path": str(self.ref)}, "outputs": [{"path": str(self.out)}], **extra})

    def test_old_clients_have_no_field(self):
        job = self.submit()[0]
        self.assertNotIn("exclude_regions", job)

    def test_stored_on_job_and_passed_to_worker(self):
        rect = {"x": 720, "y": 920, "w": 480, "h": 68}
        job = self.submit(exclude_regions=[rect])[0]
        self.assertEqual(job["exclude_regions"], [rect])
        self.assertEqual(self.jobs.get(job["id"])["exclude_regions"], [rect])
        captured = {}

        class Done(Exception):
            pass

        def popen(cmd, **kwargs):
            import json
            captured.update(json.loads(cmd[4]))
            raise Done()

        with mock.patch.object(pq_jobs.subprocess, "Popen", popen):
            self.jobs._run(job)
        self.assertEqual(captured["exclude_regions"], [rect])

    def test_rejected_with_clear_errors(self):
        with self.assertRaisesRegex(ValueError, "outside the reference picture \\(1920x1080\\)"):
            self.submit(exclude_regions=[{"x": 1900, "y": 0, "w": 100, "h": 100}])
        with self.assertRaisesRegex(ValueError, "whole numbers"):
            self.submit(exclude_regions=[{"x": "a", "y": 0, "w": 100, "h": 100}])
        with self.assertRaisesRegex(ValueError, "more than 25 %"):
            self.submit(exclude_regions=[{"x": 0, "y": 0, "w": 1920, "h": 600}])
        self.assertEqual(self.jobs.list(), [])

    def test_summary_line_counts(self):
        result = {"summary": {"vmaf": {}, "psnr_y": {}, "ssim": {}}, "alignment": {}, "compare": {"frames": 3},
                  "output": {"width": 1, "height": 1, "interlaced": False, "rate": 25, "codec": "h264"},
                  "warnings": ["a"], "overlay_regions": [{}], "excluded_regions": [{}, {}]}
        line = pq_jobs._summary_line(result)
        self.assertEqual((line["overlay_regions"], line["excluded_regions"]), (1, 2))
        self.assertNotIn("overlay_regions", pq_jobs._summary_line({**result, "overlay_regions": [], "excluded_regions": []}))


def has_libvmaf() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    filters = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return " libvmaf " in filters and "libx264" in encoders


@unittest.skipUnless(has_libvmaf(), "FFmpeg with libvmaf and libx264 is required")
class EndToEnd(unittest.TestCase):
    """Real FFmpeg/libvmaf: a changing box burned into the encode is warned about, and excluding it restores the score."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = cls.root = Path(cls.directory.name)
        ff = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        cls.reference = root / "ref.mp4"
        cls.output = root / "enc.mp4"
        cls.clean = root / "clean.mp4"
        subprocess.run(ff + ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "4", "-c:v", "libx264",
                             "-crf", "10", "-pix_fmt", "yuv420p", str(cls.reference)], check=True)
        digits = ",".join(f"drawbox=x={110 + 60 * k}:y=260:w=30:h=40:color=white:t=fill:enable='eq(mod(n\\,4)\\,{k})'"
                          for k in range(4))
        box = "drawbox=x=100:y=250:w=300:h=60:color=black:t=fill," + digits
        subprocess.run(ff + ["-i", str(cls.reference), "-vf", box, "-c:v", "libx264", "-crf", "10",
                             "-pix_fmt", "yuv420p", str(cls.output)], check=True)
        subprocess.run(ff + ["-i", str(cls.reference), "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p",
                             str(cls.clean)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def params(self, output, **extra):
        return {"model": "hd", "reference": {"path": str(self.reference), "stream": 0, "scan": "progressive"},
                "output": {"path": str(output), "stream": 0, "scan": "progressive"}, "threads": 2,
                "work_dir": str(self.root), **extra}

    def test_detect_then_exclude(self):
        plain = pq.run(self.params(self.output), lambda v: None)
        self.assertEqual(len(plain["overlay_regions"]), 1)
        found = plain["overlay_regions"][0]
        # covers every place a white digit block is drawn, and stays inside the box (where the pictures differ)
        self.assertTrue(found["x"] <= 110 and found["y"] <= 260 and found["x"] + found["w"] >= 320
                        and found["y"] + found["h"] >= 300, found)
        self.assertTrue(found["x"] >= 95 and found["y"] >= 245 and found["x"] + found["w"] <= 405
                        and found["y"] + found["h"] <= 315, found)
        self.assertNotIn("excluded_regions", plain)
        self.assertTrue(any(w.startswith("A fixed overlay was found in the output at") for w in plain["warnings"]))
        rect = {k: found[k] for k in "xywh"}
        fixed = pq.run(self.params(self.output, exclude_regions=[rect]), lambda v: None)
        self.assertEqual(fixed["excluded_regions"], [rect])
        self.assertNotIn("overlay_regions", fixed)
        self.assertTrue(any(w.startswith("Scores exclude the area") for w in fixed["warnings"]))
        self.assertGreater(fixed["summary"]["psnr_y"]["mean"], plain["summary"]["psnr_y"]["mean"] + 10)
        self.assertGreaterEqual(fixed["summary"]["vmaf"]["mean"], plain["summary"]["vmaf"]["mean"])
        # alignment and pairing are unchanged by the exclusion
        self.assertEqual(plain["alignment"], fixed["alignment"])
        self.assertEqual(plain["frames"]["output_frame"], fixed["frames"]["output_frame"])

    def test_clean_pair_has_no_key_and_scores_unchanged_by_detection(self):
        result = pq.run(self.params(self.clean), lambda v: None)
        self.assertNotIn("overlay_regions", result)
        self.assertNotIn("excluded_regions", result)

    def test_exclusion_outside_picture_fails_clearly(self):
        with self.assertRaisesRegex(ValueError, "outside the reference picture"):
            pq.run(self.params(self.output, exclude_regions=[{"x": 600, "y": 0, "w": 100, "h": 50}]), lambda v: None)


if __name__ == "__main__":
    unittest.main()
