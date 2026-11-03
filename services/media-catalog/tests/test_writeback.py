"""Page-cache bound for long NFS writes (src/media_catalog/writeback.py): the cycle 5 cluster test found an OOMKill at ~1 GiB."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from media_catalog.writeback import PartSyncer, flush_and_drop


class WritebackTest(unittest.TestCase):
    def test_flush_and_drop_keeps_the_data(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.part"
            with open(p, "wb") as f:
                f.write(b"x" * 4096)
                f.flush()
                flush_and_drop(f.fileno())
            self.assertEqual(p.read_bytes(), b"x" * 4096)

    def test_part_syncer_runs_while_the_file_grows_and_stops_promptly(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".a.ts.part"
            calls = []
            import media_catalog.writeback as wb
            real = wb.flush_and_drop
            wb.flush_and_drop = lambda fd: (calls.append(fd), real(fd))
            try:
                t0 = time.monotonic()
                with PartSyncer(p, interval=0.05):
                    time.sleep(0.12)                     # file does not exist yet: no error
                    with open(p, "wb") as f:
                        f.write(b"y" * 1000)
                    time.sleep(0.2)
                self.assertLess(time.monotonic() - t0, 3)
            finally:
                wb.flush_and_drop = real
            self.assertTrue(calls, "the syncer never flushed the growing file")
            self.assertFalse([t for t in threading.enumerate() if t.name == "part-syncer"])
