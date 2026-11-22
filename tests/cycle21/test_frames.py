"""Cycle 21 W2: frame API (index v7, t=, field=, win=), streamed decoding (first frame first, sessions),
closed-GOP seek, cache hits without a decode slot. Synthetic media made with FFmpeg (~10 s)."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from streamscope import framealign, media, pq_frames

FF = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
SOURCE = "testsrc2=size=640x360:rate=30000/1001,noise=alls=6:allf=t"


def tools() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return "libx264" in encoders and "mpeg2video" in encoders


def full_decode_checksums(path: Path, chain: str) -> list[str]:
    """showinfo checksums of every picture of a decode from the file start (the reference for identity)."""
    result = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-copyts", "-i", str(path), "-map", "0:v:0",
                             "-vf", f"{chain + ',' if chain else ''}showinfo", "-f", "null", "-"],
                            capture_output=True, text=True, check=True)
    return re.findall(r"checksum:(\w+)", result.stderr)


@unittest.skipUnless(tools(), "FFmpeg with libx264 and mpeg2video is required")
class FrameApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = cls.root = Path(cls.directory.name)
        cls.ts = root / "gop.ts"  # H.264 with IDR every 30 pictures (closed entries)
        subprocess.run(FF + ["-f", "lavfi", "-i", SOURCE, "-t", "10", "-c:v", "libx264", "-preset", "veryfast",
                             "-g", "30", "-keyint_min", "30", "-sc_threshold", "0", "-bf", "2", str(cls.ts)],
                       check=True)
        cls.interlaced = root / "tff.ts"  # MPEG-2, field-coded top field first, open GOPs
        subprocess.run(FF + ["-f", "lavfi", "-i", "testsrc2=size=720x480:rate=60000/1001", "-t", "6", "-vf",
                             "tinterlace=mode=interleave_top,setfield=tff", "-c:v", "mpeg2video", "-q:v", "3",
                             "-g", "12", "-flags", "+ilme+ildct", str(cls.interlaced)], check=True)
        cls.containers = {}
        for ext, args in ((".mp4", ["-c:v", "libx264", "-preset", "veryfast", "-g", "25", "-bf", "2"]),
                          (".mov", ["-c:v", "libx264", "-preset", "veryfast", "-g", "25"]),
                          (".mkv", ["-c:v", "libx264", "-preset", "veryfast", "-g", "25"]),
                          (".mxf", ["-c:v", "mpeg2video", "-q:v", "3", "-g", "12"]),
                          (".y4m", ["-pix_fmt", "yuv420p"])):
            path = root / f"clip{ext}"
            subprocess.run(FF + ["-f", "lavfi", "-i", SOURCE, "-t", "3", *args, str(path)], check=True)
            cls.containers[ext] = path

    @classmethod
    def tearDownClass(cls):
        media.reset_sessions()
        cls.directory.cleanup()

    def cache(self, name: str) -> Path:
        path = self.root / f"cache-{name}"
        shutil.rmtree(path, ignore_errors=True)
        path.mkdir()
        return path

    # ---------------------------------------------------------------- index v7
    def test_index_v7_on_other_containers(self):
        for ext, path in self.containers.items():
            with self.subTest(ext):
                cache = self.cache("idx" + ext)
                index = media.build_frame_index(path, 0, cache)
                self.assertEqual(index["version"], 7)
                self.assertNotEqual(index["container"], "ts")
                probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "0", "-show_entries",
                                        "frame=pts_time", "-of", "csv=p=0", str(path)], capture_output=True,
                                       text=True, check=True).stdout.split()
                values = [value.split(",")[0] for value in probe]
                times = sorted(float(value) for value in values if value not in ("", "N/A"))
                self.assertEqual(index["count"], len(times))
                for value, pts in zip(times, index["pts"]):
                    self.assertAlmostEqual(pts / 90000, value, delta=2e-5)
                # display-order picture n equals the n-th picture of a full decode
                checks = full_decode_checksums(path, "")
                for n in (0, 7, 40, index["count"] - 1):
                    _, info = media.extract_frame(path, index, n, "png", "off", "auto", cache)
                    self.assertEqual(info["checksum"], checks[n], f"{ext} picture {n}")
                    self.assertAlmostEqual(info["pts_time"], times[n], delta=2e-5)

    def test_closed_gop_seek_and_pixel_identity(self):
        cache = self.cache("ts")
        index = media.build_frame_index(self.ts, 0, cache)
        self.assertEqual(index["container"], "ts")
        self.assertTrue(all(index["access"][k] == "IDR" for k in index["key"]))
        n = 75
        self.assertIsNotNone(index["seek1"][n])
        self.assertLess(index["seek"][n], index["seek1"][n])  # two keyframes back vs one
        checks = full_decode_checksums(self.ts, "")
        for fmt in ("jpg", "png"):
            for k in (0, 29, 30, 31, 75, 120, 299):
                _, info = media.extract_frame(self.ts, index, k, fmt, "off", "auto", cache)
                self.assertEqual(info["checksum"], checks[k], (fmt, k))

    def test_deinterlaced_and_field_pictures_match_full_decodes(self):
        cache = self.cache("tff")
        index = media.build_frame_index(self.interlaced, 0, cache)
        frames = full_decode_checksums(self.interlaced, "bwdif=mode=send_frame:parity=tff:deint=interlaced")
        fields = full_decode_checksums(self.interlaced, framealign_field_chain())
        self.assertEqual(len(fields), 2 * index["count"])
        for k in (0, 1, 11, 12, 13, 50, index["count"] - 1):
            _, info = media.extract_frame(self.interlaced, index, k, "png", "auto", "tff", cache)
            self.assertEqual(info["checksum"], frames[k], ("frame", k))
            for field in (0, 1):
                _, info = media.extract_frame(self.interlaced, index, k, "png", "off", "tff", cache, field=field)
                self.assertEqual(info["checksum"], fields[2 * k + field], ("field", k, field))
                self.assertEqual(info["field"], field)

    def test_t_selects_the_signature_picture(self):
        cache = self.cache("t")
        index = media.build_frame_index(self.interlaced, 0, cache)
        scan = {"interlaced": True, "parity": "tff"}
        sig = framealign.signatures(self.interlaced, 0, mode="pq", scan=scan, cache_dir=None)
        for picture in (0, 1, 26, 101):
            field = int(sig.fields[picture])
            t = float(sig.pts[picture - field])
            n = media.frame_at_time(index, t)
            self.assertEqual(n, picture // 2)
        with self.assertRaisesRegex(ValueError, "no picture at t"):
            media.frame_at_time(index, 999.0)

    # ---------------------------------------------------------------- speed paths
    def test_first_frame_first_and_session_equals_window(self):
        cache = self.cache("session")
        index = media.build_frame_index(self.ts, 0, cache)
        media.reset_sessions()
        started = time.time()
        data, info = media.extract_frame(self.ts, index, 100, "jpg", "off", "auto", cache)
        first = time.time() - started
        self.assertEqual(info["decode_window"], "session")
        status = media.session_status()
        self.assertEqual(status["sessions"], 1)  # still decoding ahead after the first picture was returned
        stepped = [hashlib.sha1(media.extract_frame(self.ts, index, k, "jpg", "off", "auto", cache)[0]).hexdigest()
                   for k in range(100, 150)]
        media.reset_sessions()
        window = media._decode_window(self.ts, index, list(range(100, 150)), "jpg", "off", "auto", 0.5)
        self.assertEqual(stepped, [hashlib.sha1(window[k][0]).hexdigest() for k in range(100, 150)])
        self.assertLess(first, 30)

    def test_cache_hit_needs_no_decode_slot(self):
        cache = self.cache("slot")
        index = media.build_frame_index(self.ts, 0, cache)
        media.extract_frame(self.ts, index, 10, "jpg", "off", "auto", cache, window=1)
        slots = threading.BoundedSemaphore(1)
        slots.acquire()  # another request holds the only slot
        try:
            started = time.time()
            _, info = media.extract_frame(self.ts, index, 10, "jpg", "off", "auto", cache, slots=slots)
            self.assertTrue(info["cached"])
            self.assertLess(time.time() - started, 1)
            result: list = []
            worker = threading.Thread(target=lambda: result.append(
                media.extract_frame(self.ts, index, 200, "jpg", "off", "auto", cache, slots=slots)))
            worker.start()
            worker.join(1.5)
            self.assertTrue(worker.is_alive())  # a miss waits for the slot
        finally:
            slots.release()
        worker.join(60)
        self.assertTrue(result)

    def test_backward_stepping_and_single_picture(self):
        cache = self.cache("back")
        index = media.build_frame_index(self.ts, 0, cache)
        media.reset_sessions()
        media.extract_frame(self.ts, index, 201, "png", "off", "auto", cache, window=1)
        data, info = media.extract_frame(self.ts, index, 200, "png", "off", "auto", cache)
        self.assertEqual(info["decode_window"], 12)  # window before n, as in 0.15
        cached = media.cached_frame(self.ts, index, 189, "png", "off", "auto", cache)
        self.assertIsNotNone(cached)
        _, single = media.extract_frame(self.ts, index, 250, "png", "off", "auto", cache, window=1)
        self.assertEqual(single["decode_window"], 1)
        self.assertIsNone(media.cached_frame(self.ts, index, 251, "png", "off", "auto", cache))

    def test_thumbnail_pair_by_timestamp(self):
        cache = self.cache("pair")
        sig = framealign.signatures(self.ts, 0, mode="pq", scan={"interlaced": False}, cache_dir=None)
        result = {"reference": {"path": str(self.ts), "index": 0, "interlaced": False, "parity": "auto"},
                  "output": {"path": str(self.ts), "index": 0, "interlaced": False, "parity": "auto"},
                  "frames": {"output_frame": [40], "reference_frame": [40], "ref_pts": [float(sig.pts[40])],
                             "out_pts": [float(sig.pts[40])], "ref_field": [None], "out_field": [None],
                             "t": [1.3347], "ref_t": [1.3347]}}
        ref, out = pq_frames.thumbnail_pair({}, result, 40, 320, cache_dir=cache)
        self.assertEqual(ref, out)
        self.assertTrue(ref.startswith(b"\xff\xd8"))
        old = {**result, "frames": {k: v for k, v in result["frames"].items() if not k.endswith(("_pts", "_field"))}}
        self.assertFalse(pq_frames.pair(old, 40)["exact"])
        self.assertTrue(pq_frames.thumbnail_pair({}, old, 40, 320, cache_dir=cache)[0].startswith(b"\xff\xd8"))


def framealign_field_chain() -> str:
    return "bwdif=mode=send_field:parity=tff:deint=all"


if __name__ == "__main__":
    unittest.main()
