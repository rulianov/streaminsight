"""Keeps the page cache of a long NFS write small.

Why: pages written to NFS stay dirty/unstable until a COMMIT, and the cgroup writeback of the kernel does not cover NFS, so the pages
of a multi-GiB upload are charged to the container's memory cgroup until the process stops. At the 1 GiB limit the kernel kills the
container (OOMKilled, exit 137, anon RSS only ~40 MiB). Found by the cycle 5 cluster tester at ~1 GiB of any upload. The fix is to
fsync (one NFS COMMIT) and drop the cached pages (`posix_fadvise DONTNEED`) every SYNC_EVERY bytes.
"""
from __future__ import annotations

import os
from pathlib import Path

SYNC_EVERY = 32 << 20


def flush_and_drop(fd: int) -> None:
    os.fsync(fd)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError):           # AttributeError: platforms without posix_fadvise (tests on macOS)
        pass


class SyncedBody:
    """Request-body wrapper for the unmodified legacy `_upload`, which reads 1 MiB and writes it to `.<name>.part` in a plain loop.
    Every SYNC_EVERY bytes the reader first fsyncs that file by path (an fsync on any descriptor flushes the inode's dirty pages) and drops
    the cached pages. The fsync BLOCKS the upload thread, so the client is held back to the speed of the NFS share (back-pressure): a
    helper thread that only syncs in the background is not enough, because the client can write faster than NFS commits (measured:
    ~65 MB/s in, ~45 MB/s out, the container died at the 1 GiB limit with 800 MiB dirty)."""

    def __init__(self, raw: object, part: Path) -> None:
        self._raw, self._part, self._unsynced = raw, part, 0

    def read(self, size: int = -1) -> bytes:
        if self._unsynced >= SYNC_EVERY:
            self.sync()
        data = self._raw.read(size)
        self._unsynced += len(data)
        return data

    def sync(self) -> None:
        self._unsynced = 0
        try:
            fd = os.open(self._part, os.O_RDONLY)
        except OSError:
            return
        try:
            flush_and_drop(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def __getattr__(self, name: str) -> object:
        return getattr(self._raw, name)
