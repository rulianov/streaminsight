"""MPEG transport stream detection by content (cycle 27): the file extension is only a hint.

A file is a transport stream when, within its first SNIFF_BYTES, a 0x47 sync byte repeats every 188 bytes for at
least MIN_PACKETS packets (plain TS), or every 192 bytes (BDAV / m2ts: 4-byte prefix per packet). Leading junk is
skipped. A file too short to hold MIN_PACKETS packets falls back to its extension (TS_EXTENSIONS); an empty or
unreadable file is never a transport stream. Results are cached per (path, size, mtime_ns) in a bounded LRU, so
listing thousands of unchanged files reads nothing after the first pass.

Pure stdlib: the ts-analysis service imports `is_mpegts` from this module.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

SYNC = 0x47
MIN_PACKETS = 4
SNIFF_BYTES = 2048
CACHE_SIZE = 20000

# Broad extension fallback, used only for files too small to sniff.
TS_EXTENSIONS = frozenset({
    ".ts", ".tp", ".trp", ".m2ts", ".mts", ".m2t", ".mpg", ".mpeg", ".mpeg2", ".mp2t", ".tsv", ".mod", ".tod", ".bdav",
})

NOT_TS_MESSAGE = ("Transport analysis needs an MPEG-TS file (a transport stream with 188- or 192-byte packets, "
                  "whatever the file extension)")

_cache: OrderedDict[tuple[str, int, int], bool] = OrderedDict()
_lock = threading.Lock()


def sniff_bytes(data: bytes) -> bool:
    """True when `data` (the head of a file, at least MIN_PACKETS packets long) holds repeating TS sync bytes."""
    for step in (188, 192):
        last = MIN_PACKETS - 1
        for start in range(0, len(data) - last * step):
            if data[start] == SYNC and all(data[start + k * step] == SYNC for k in range(1, MIN_PACKETS)):
                return True
    return False


def _detect(path: Path, size: int) -> bool:
    if size < (MIN_PACKETS - 1) * 188 + 1:
        return path.suffix.lower() in TS_EXTENSIONS
    with open(path, "rb") as handle:
        return sniff_bytes(handle.read(SNIFF_BYTES))


def is_mpegts(path: Any) -> bool:
    path = Path(path)
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size <= 0:
            return False
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        with _lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        result = _detect(path, stat.st_size)
    except OSError:
        return False
    with _lock:
        _cache[key] = result
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return result


def clear_cache() -> None:
    with _lock:
        _cache.clear()


__all__ = ["is_mpegts", "sniff_bytes", "clear_cache", "TS_EXTENSIONS", "NOT_TS_MESSAGE", "SNIFF_BYTES", "MIN_PACKETS"]
