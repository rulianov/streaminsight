"""Cycle 26: an MPTS is decoded by PID (byte slices number their streams by their own PMT order). Real FFmpeg, a tiny
two-program transport stream."""
from __future__ import annotations

import json
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from streamscope import media

from .helpers import HAVE_FFMPEG, Replica, make_store


def make_mpts(path: Path) -> Path:
    ff = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    for n, size in enumerate(("64x48", "96x72")):
        subprocess.run(ff + ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration=2", "-c:v", "libx264", "-g", "10",
                             "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(path.parent / f"p{n}.mp4")], check=True)
    subprocess.run(ff + ["-i", str(path.parent / "p0.mp4"), "-i", str(path.parent / "p1.mp4"), "-map", "0:v", "-map", "1:v",
                         "-c", "copy", "-program", "title=A:program_num=11:st=0", "-program", "title=B:program_num=22:st=1",
                         "-streamid", "0:257", "-streamid", "1:513", "-f", "mpegts", str(path)], check=True)
    return path


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
class MptsDecodeByPid(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-mpts-")).resolve()
        (self.tmp / "media").mkdir()
        self.store = make_store("memory")
        self.r = Replica(self.tmp, self.store, "pod-a")
        self.addCleanup(self.r.stop)
        self.mux = make_mpts(self.tmp / "media" / "mux.ts")

    def test_info_lists_pid_and_program_per_stream(self):
        status, _, body = self.r.req("GET", f"/api/media/info?path={self.mux}")
        self.assertEqual(status, 200)
        streams = json.loads(body)["streams"]
        self.assertEqual([(s["pid"], s["program"], s["width"]) for s in streams], [(257, 11, 64), (513, 22, 96)])

    def test_frames_of_each_service_have_their_own_picture_size(self):
        for stream, size in ((0, (64, 48)), (1, (96, 72))):
            status, _, body = self.r.req("GET", f"/api/media/index?path={self.mux}&stream={stream}")
            self.assertEqual(status, 200, body)
            index = json.loads(body)
            self.assertEqual(index["stream"]["pid"], (257, 513)[stream])
            status, headers, png = self.r.req(
                "GET", f"/api/media/frame?path={self.mux}&stream={stream}&n=3&fmt=png&index={index['version']}")
            self.assertEqual(status, 200)
            self.assertEqual(struct.unpack(">II", png[16:24]), size)

    def test_ts_frame_folders_carry_the_pid_token(self):
        index = media.build_frame_index(self.mux, 1, self.tmp / "cache")
        folder = media._frame_cache_dir(self.tmp / "cache", self.mux, index, "png", "off", "auto")
        version = media.KEY_INDEX_VERSION if index.get("version") == media.INDEX_VERSION else index.get("version")
        plain = media._file_key(self.mux, 1, version, media._decoder_revision(), "png", "off", "auto")
        self.assertNotEqual(folder.name, plain)


if __name__ == "__main__":
    unittest.main()
