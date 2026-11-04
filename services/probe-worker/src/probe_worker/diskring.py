"""Disk ring buffer (design 5): the datagram index in memory, the data in 4-second append-only segment files.

`DiskRing` implements exactly what the baseline `StreamWorker` uses of its `deque[(stamp, bytes)]`: `append((t, raw))`, `popleft()`,
`__bool__`, `__len__`, `__getitem__` for 0 and -1, and `__iter__` (yields `(t, bytes)` read with `pread`). Callers hold `StreamWorker.lock`
(receive loop, capture, preroll, thumbnail), so the ring has no lock of its own. A segment file is unlinked once its last entry is popped.
"""
from __future__ import annotations

import os
from collections import deque
from pathlib import Path
from typing import Iterator

SEGMENT_SECONDS = 4.0
PREFIX = "seg-"


class _Segment:
    __slots__ = ("number", "path", "fd", "size", "live", "started")

    def __init__(self, number: int, path: Path, started: float) -> None:
        self.number, self.path, self.started = number, path, started
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC, 0o600)
        self.size = 0
        self.live = 0

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class DiskRing:
    def __init__(self, directory: str | Path, segment_seconds: float = SEGMENT_SECONDS) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        for stale in self.directory.glob(f"{PREFIX}*.bin"):          # left by a previous container of this pod
            try:
                stale.unlink()
            except OSError:
                pass
        self.segment_seconds = segment_seconds
        self._index: deque[tuple[float, _Segment, int, int]] = deque()
        self._segments: dict[int, _Segment] = {}
        self._current: _Segment | None = None
        self._counter = 0
        self.bytes = 0

    # ------------------------------------------------------------------ deque protocol
    def append(self, item: tuple[float, bytes]) -> None:
        stamp, raw = item
        segment = self._current
        if segment is None or stamp - segment.started >= self.segment_seconds:
            segment = self._open(stamp)
        offset = segment.size
        written = os.write(segment.fd, raw)
        if written != len(raw):                                       # regular files do not short-write; never index half a datagram
            os.ftruncate(segment.fd, offset)
            raise OSError("short write to the ring segment")
        segment.size += written
        segment.live += 1
        self._index.append((stamp, segment, offset, written))
        self.bytes += written

    def popleft(self) -> tuple[float, bytes]:
        stamp, segment, offset, length = self._index.popleft()
        data = os.pread(segment.fd, length, offset)
        self._release(segment, length)
        return stamp, data

    def __bool__(self) -> bool:
        return bool(self._index)

    def __len__(self) -> int:
        return len(self._index)

    def __getitem__(self, position: int) -> tuple[float, bytes]:
        if position not in (0, -1):
            raise IndexError("DiskRing supports only the first and the last entry")
        stamp, segment, offset, length = self._index[position]
        return stamp, os.pread(segment.fd, length, offset)

    def __iter__(self) -> Iterator[tuple[float, bytes]]:
        for stamp, segment, offset, length in list(self._index):
            yield stamp, os.pread(segment.fd, length, offset)

    def clear(self) -> None:
        while self._index:
            _, segment, _, length = self._index.popleft()
            self._release(segment, length)

    # ------------------------------------------------------------------ segments
    def _open(self, stamp: float) -> _Segment:
        previous = self._current
        self._counter += 1
        segment = _Segment(self._counter, self.directory / f"{PREFIX}{self._counter:010d}.bin", stamp)
        self._segments[segment.number] = segment
        self._current = segment
        if previous is not None and previous.live == 0:
            self._drop(previous)
        return segment

    def _release(self, segment: _Segment, length: int) -> None:
        segment.live -= 1
        self.bytes -= length
        if segment.live == 0 and segment is not self._current:
            self._drop(segment)

    def _drop(self, segment: _Segment) -> None:
        self._segments.pop(segment.number, None)
        segment.close()

    def segment_files(self) -> list[Path]:
        return sorted(self.directory.glob(f"{PREFIX}*.bin"))

    def disk_bytes(self) -> int:
        return sum(s.size for s in self._segments.values())

    def close(self) -> None:
        for segment in list(self._segments.values()):
            self._drop(segment)
        self._index.clear()
        self._current = None
