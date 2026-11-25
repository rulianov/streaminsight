"""Cycle 27 W1: MPEG-TS detection by content."""
import os
import tempfile
import unittest
from pathlib import Path

from streamscope import tsdetect
from streamscope.tsdetect import is_mpegts


def ts(packets=10, step=188, prefix=0, junk=b""):
    return junk + b"".join(b"\0" * prefix + b"\x47\x1f\xff\x10" + b"\xff" * (step - prefix - 4)
                           for _ in range(packets))


class DetectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        tsdetect.clear_cache()

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return path

    def test_odd_extensions_by_content(self):
        for name in ("a.bin", "b.dat", "noext", "c.xyz"):
            self.assertTrue(is_mpegts(self.put(name, ts())), name)

    def test_other_containers_named_ts_are_not_ts(self):
        mp4 = b"\0\0\0\x20ftypisom" + b"\0" * 3000
        mkv = b"\x1a\x45\xdf\xa3" + b"\x01" * 3000
        mxf = b"\x06\x0e\x2b\x34\x02\x05\x01\x01" + b"\0" * 3000
        for name, data in (("a.ts", mp4), ("b.ts", mkv), ("c.ts", mxf)):
            self.assertFalse(is_mpegts(self.put(name, data)), name)

    def test_m2ts_192_junk_and_truncated(self):
        self.assertTrue(is_mpegts(self.put("a.bin", ts(step=192, prefix=4))))
        self.assertTrue(is_mpegts(self.put("b.bin", ts(junk=b"\x47junk" * 37))))
        self.assertTrue(is_mpegts(self.put("c.bin", ts(packets=5)[:-50])))    # truncated in the last packet
        self.assertFalse(is_mpegts(self.put("d.bin", ts(packets=3)[:-5])))    # too short, odd extension
        self.assertTrue(is_mpegts(self.put("e.ts", ts(packets=1)[:20])))     # tiny: extension fallback
        self.assertFalse(is_mpegts(self.put("empty.ts", b"")))
        self.assertFalse(is_mpegts(self.dir / "missing.ts"))
        self.assertFalse(is_mpegts(self.dir))

    def test_cache_and_invalidation(self):
        path = self.put("a.bin", ts())
        self.assertTrue(is_mpegts(path))
        before = os.stat(path)
        path.write_bytes(b"\0" * len(ts()))                         # same size, new content
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))  # same mtime: the cache still answers
        self.assertTrue(is_mpegts(path))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        self.assertFalse(is_mpegts(path))


if __name__ == "__main__":
    unittest.main()
