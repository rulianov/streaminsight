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

SYNC_EVERY = 128 << 20


def flush_and_drop(fd: int) -> None:
    os.fsync(fd)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError):           # AttributeError: platforms without posix_fadvise (tests on macOS)
        pass


class Flusher:
    """Double-buffered write-behind: every SYNC_EVERY bytes `kick(path)` starts fsync+drop of that file on a helper thread and the
    caller carries on receiving the next window; a second `kick` first waits for the previous flush. So at most two windows are dirty
    (bounded cgroup page cache) and the writer is held back to the speed of NFS (back-pressure) while network receive and NFS COMMIT
    overlap. A synchronous fsync every 32 MiB alone measured only ~10 MB/s here: one NFS COMMIT costs about a second of fixed latency."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None

    def kick(self, path: Path | str) -> None:
        self.wait()
        self._thread = threading.Thread(target=self._flush, args=(path,), name="nfs-flush", daemon=True)
        self._thread.start()

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    @staticmethod
    def _flush(path: Path | str) -> None:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            flush_and_drop(fd)
        except OSError:
            pass
        finally:
            os.close(fd)


class SyncedBody:
    """Request-body wrapper for the unmodified legacy `_upload`, which reads 1 MiB and writes it to `.<name>.part` in a plain loop.
    Every SYNC_EVERY bytes it kicks a Flusher for that file (a background-only sync every second was not enough: the client writes faster
    than NFS commits; measured ~65 MB/s in, ~45 MB/s out, and the container died at the 1 GiB limit with 800 MiB dirty)."""

    def __init__(self, raw: object, part: Path) -> None:
        self._raw, self._part, self._unsynced, self._flusher = raw, part, 0, Flusher()

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        self._unsynced += len(data)
        if self._unsynced >= SYNC_EVERY:
            self._unsynced = 0
            self._flusher.kick(self._part)
        return data

    def close(self) -> None:
        self._flusher.wait()

    def __getattr__(self, name: str) -> object:
        return getattr(self._raw, name)
