"""DiskRing behaves like the deque it replaces, down to the bytes of a capture, the preroll cutoff and `buffer_seconds`."""
from __future__ import annotations

import os
import random
import tempfile
import time
import unittest
from unittest import mock
from collections import deque
from pathlib import Path

from streamscope import monitor

from probe_worker.child import worker_class
from probe_worker.diskring import DiskRing

from . import helpers  # noqa: F401


class DequeEquivalence(unittest.TestCase):
    def test_randomised_operation_sequences(self):
        for seed in range(12):
            rng = random.Random(seed)
            with tempfile.TemporaryDirectory() as tmp:
                ring, ref = DiskRing(tmp, segment_seconds=rng.choice([0.5, 1.0, 4.0])), deque()
                clock = 1000.0
                for _ in range(1500):
                    op = rng.random()
                    if op < 0.62:
                        clock += rng.random() * 0.05
                        raw = bytes(rng.getrandbits(8) for _ in range(rng.choice([188, 376, 1316, 7 * 188])))
                        ring.append((clock, raw))
                        ref.append((clock, raw))
                    elif op < 0.80 and ref:                                   # the receive loop's trim: pop while older than the cutoff
                        cutoff = clock - rng.random() * 3
                        while ref and ref[0][0] < cutoff:
                            self.assertEqual(ring.popleft(), ref.popleft())
                        self.assertEqual(bool(ring), bool(ref))
                    elif op < 0.85 and ref:
                        self.assertEqual(ring.popleft(), ref.popleft())
                    elif op < 0.97:
                        self.assertEqual(len(ring), len(ref))
                        self.assertEqual(bool(ring), bool(ref))
                        if ref:
                            self.assertEqual((ring[0], ring[-1]), (ref[0], ref[-1]))
                    else:
                        cutoff = clock - rng.random() * 5
                        self.assertEqual([d for t, d in ring if t >= cutoff], [d for t, d in ref if t >= cutoff])
                self.assertEqual(list(ring), list(ref))
                self.assertEqual(b"".join(d for _, d in ring), b"".join(d for _, d in ref))
                # every live segment file is referenced by the index; expired ones are gone
                live = {s.path.name for s in ring._segments.values()}
                self.assertEqual({p.name for p in ring.segment_files()}, live)
                self.assertEqual(ring.bytes, sum(len(d) for _, d in ref))
                ring.close()
                self.assertEqual(ring.segment_files(), [])

    def test_segment_files_are_deleted_as_they_expire_and_bounded_by_the_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            ring = DiskRing(tmp, segment_seconds=4.0)
            window, rate, size = 30.0, 100, 1316                              # 30 s window, 100 datagrams/s
            peak = 0
            clock = 0.0
            for i in range(40 * rate):
                clock = i / rate
                ring.append((clock, bytes(size)))
                while ring and ring[0][0] < clock - window:
                    ring.popleft()
                peak = max(peak, ring.disk_bytes())
            window_bytes = int(window * rate * size)
            self.assertLess(peak, window_bytes + 2 * 4 * rate * size + size)  # window + one segment being written + one being expired
            self.assertLessEqual(len(ring.segment_files()), 10)
            self.assertGreaterEqual(len(ring.segment_files()), 7)
            self.assertEqual(ring.bytes, len(ring) * size)

    def test_stale_segments_of_a_previous_container_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "seg-0000000042.bin").write_bytes(b"old")
            (Path(tmp) / "keep.txt").write_text("x")
            DiskRing(tmp)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["keep.txt"])

    def test_only_first_and_last_are_indexable(self):
        with tempfile.TemporaryDirectory() as tmp:
            ring = DiskRing(tmp)
            ring.append((1.0, b"a"))
            with self.assertRaises(IndexError):
                ring[1]
            with self.assertRaises(IndexError):
                DiskRing(tmp)[0]


class StreamWorkerIntegration(unittest.TestCase):
    """The baseline methods that read the ring, on a worker whose ring was swapped (no receive loop is started)."""

    def make(self, tmp: str, disk: bool):
        env = {"PROBE_RING_BUFFER": "disk" if disk else "memory", "PROBE_RING_DIR": str(Path(tmp) / "ring")}
        cls = worker_class(env)
        old = os.environ.get("PROBE_RING_DIR")
        os.environ["PROBE_RING_DIR"] = env["PROBE_RING_DIR"]
        try:
            worker = cls(monitor.StreamConfig(id="x", name="x", url="udp://127.0.0.1:1", capture_seconds=30), object(), Path(tmp) / "cap")
        finally:
            if old is None:
                os.environ.pop("PROBE_RING_DIR", None)
            else:
                os.environ["PROBE_RING_DIR"] = old
        worker.status = "running"
        return worker

    def test_class_selection(self):
        self.assertIs(worker_class({}), monitor.StreamWorker)
        self.assertIs(worker_class({"PROBE_RING_BUFFER": "memory"}), monitor.StreamWorker)
        disk = worker_class({"PROBE_RING_BUFFER": "disk"})
        self.assertTrue(issubclass(disk, monitor.StreamWorker) and disk is not monitor.StreamWorker)
        both = worker_class({"PROBE_RING_BUFFER": "disk", "PROBE_BIND_GROUP_ADDRESS": "true"})
        self.assertTrue(both.__mro__[1].__name__ == "BindGroupMixin" or any(c.__name__ == "BindGroupMixin" for c in both.__mro__))
        self.assertTrue(any(c.__name__ == "DiskRingMixin" for c in both.__mro__))

    def test_capture_preroll_state_and_thumbnail_slice_equal_the_memory_ring(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory, disk = self.make(tmp + "/m", False), self.make(tmp + "/d", True)
            self.assertIsInstance(memory.ring, deque)
            self.assertIsInstance(disk.ring, DiskRing)
            rng, now = random.Random(3), time.time()
            for i in range(600):
                item = (now - 29.0 + i * 0.05, bytes(rng.getrandbits(8) for _ in range(1316)))
                memory.ring.append(item)
                disk.ring.append(item)
            for worker in (memory, disk):
                worker.last_sample = {}
            self.assertEqual(memory.state()["buffer_seconds"], disk.state()["buffer_seconds"])
            self.assertAlmostEqual(memory.state()["buffer_seconds"], 29.95, places=1)
            self.assertEqual(memory.capture("c.ts").read_bytes(), disk.capture("c.ts").read_bytes())
            self.assertEqual(memory.capture("c.ts").stat().st_size, 600 * 1316)
            # preroll with a cutoff (a trigger's pre_s) and without (include_buffer)
            for pre_s in (None, 10.0):
                started = []
                fixed = time.time()
                for worker in (memory, disk):
                    with mock.patch("streamscope.monitor.time.time", return_value=fixed):      # the same cutoff for both rings
                        info = worker.start_recording(None, True, False, pre_s=pre_s)
                    deadline = time.monotonic() + 5
                    while not Path(info["path"]).exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    worker._finish_recording("test")
                    worker.last_recorder.done.wait(5)
                    started.append(Path(info["path"]).read_bytes())
                    time.sleep(1.1)                                           # the recording name has a one second resolution
                self.assertEqual(started[0], started[1])
                self.assertGreater(len(started[0]), 0)
            # the receive loop's append/trim idiom (monitor.py:857-867)
            t = time.time()
            for worker in (memory, disk):
                with worker.lock:
                    worker.ring.append((t, b"\x47" * 188))
                    cutoff = t - 10
                    while worker.ring and worker.ring[0][0] < cutoff:
                        worker.ring.popleft()
            self.assertEqual(len(memory.ring), len(disk.ring))
            self.assertEqual(memory.state()["buffer_seconds"], disk.state()["buffer_seconds"])


if __name__ == "__main__":
    unittest.main()
