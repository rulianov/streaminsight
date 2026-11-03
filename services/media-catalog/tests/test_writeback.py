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

    def test_synced_body_syncs_the_part_every_window_and_passes_data_through(self):
        import io
        import media_catalog.writeback as wb
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".a.ts.part"
            p.write_bytes(b"")
            calls = []
            real = wb.flush_and_drop
            wb.flush_and_drop = lambda fd: (calls.append(fd), real(fd))
            old = wb.SYNC_EVERY
            wb.SYNC_EVERY = 4096
            try:
                body = wb.SyncedBody(io.BytesIO(b"z" * 20000), p)
                got = b"".join(iter(lambda: body.read(1024), b""))
            finally:
                wb.flush_and_drop, wb.SYNC_EVERY = real, old
            self.assertEqual(got, b"z" * 20000)
            self.assertGreaterEqual(len(calls), 4)
            self.assertEqual(body.tell(), 20000)           # attribute passthrough
