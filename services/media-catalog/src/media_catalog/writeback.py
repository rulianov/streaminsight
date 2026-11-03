"""Keeps the page cache of a long NFS write small.

Why: pages written to NFS stay dirty/unstable until a COMMIT, and the cgroup writeback of the kernel does not cover NFS, so the pages
of a multi-GiB upload are charged to the container's memory cgroup until the process stops. At the 1 GiB limit the kernel kills the
container (OOMKilled, exit 137, anon RSS only ~40 MiB). Found by the cycle 5 cluster tester at ~1 GiB of any upload. The fix is to
fsync (one NFS COMMIT) and drop the cached pages (`posix_fadvise DONTNEED`) every SYNC_EVERY bytes.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

SYNC_EVERY = 32 << 20


def flush_and_drop(fd: int) -> None:
    os.fsync(fd)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError):           # AttributeError: platforms without posix_fadvise (tests on macOS)
        pass


class PartSyncer:
    """For the unmodified legacy `_upload`, which writes `.<name>.part` in a plain loop: a helper thread opens the same file by path
    every `interval` seconds, fsyncs it (that flushes the inode's dirty pages whichever descriptor wrote them) and drops the cache."""

    def __init__(self, part: Path, interval: float = 1.0) -> None:
        self.part, self.interval = part, interval
        self.halt = threading.Event()
        self.thread = threading.Thread(target=self._run, name="part-syncer", daemon=True)

    def __enter__(self) -> "PartSyncer":
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.halt.set()
        self.thread.join(timeout=30)

    def _run(self) -> None:
        while not self.halt.wait(self.interval):
            try:
                fd = os.open(self.part, os.O_RDONLY)
            except OSError:
                continue
            try:
                flush_and_drop(fd)
            except OSError:
                pass
            finally:
                os.close(fd)
