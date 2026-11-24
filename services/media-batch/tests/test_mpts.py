"""Cycle 26: the frame index decodes an MPTS stream by PID and finds the streams of a dense capture that starts mid-GOP
(deep probe). Real FFmpeg; the capture is 6 programs at a muxrate that pushes the first keyframe past the default
5 MB probe window."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from streamscope import media


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not available")
class FrameIndexOfAnMpts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-mpts-")).resolve()

    def make(self, programs: int, seconds: int, muxrate: str | None) -> Path:
        args, maps, progs, ids = [], [], [], []
        for i in range(programs):
            args += ["-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=25:duration={seconds}"]
            maps += ["-map", f"{i}:v"]
            progs += ["-program", f"title=S{i + 1}:program_num={i + 1}:st={i}"]
            ids += ["-streamid", f"{i}:{256 + i}"]
        full = self.tmp / "full.ts"
        extra = ["-muxrate", muxrate] if muxrate else []
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, *maps, *progs, *ids, "-c:v", "libx264",
                        "-preset", "ultrafast", "-b:v", "4M", "-g", "75", "-pix_fmt", "yuv420p", *extra, "-f", "mpegts",
                        str(full)], check=True)
        return full

    def test_index_by_pid_on_a_complete_mpts(self):
        mux = self.make(3, 3, None)
        videos = [s for s in media.probe(mux)["streams"] if s["type"] == "video"]
        self.assertEqual(sorted(s["pid"] for s in videos), [256, 257, 258])
        for s in videos:
            index = media.build_frame_index(mux, s["index"], self.tmp / "cache")
            self.assertEqual((index["stream"]["pid"], index["count"]), (s["pid"], 75))

    def test_deep_probe_lets_the_job_index_a_mid_gop_cut(self):
        full = self.make(6, 6, "80M")
        cut = self.tmp / "cut.ts"
        cut.write_bytes(full.read_bytes()[3_000_000 // 188 * 188:])
        videos = [s for s in media.probe(cut)["streams"] if s["type"] == "video"]
        self.assertEqual(len(videos), 6)
        index = media.build_frame_index(cut, videos[0]["index"], self.tmp / "cache")
        self.assertGreater(index["count"], 10)
        self.assertEqual(index["stream"]["pid"], videos[0]["pid"])


if __name__ == "__main__":
    unittest.main()
