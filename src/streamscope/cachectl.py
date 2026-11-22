"""Media cache catalog, leases, pins, eviction policy and cleaner (cycle 24, docs/cycle24-media-cache-cleaning.md).

Standard library only (psycopg is imported lazily for the PostgreSQL backend of the containers); the services vendor this
file byte for byte (tests compare the copies).

Model
* An *entry* is one rebuildable cache item, named by its path relative to the cache dir (`proxy/<key>.mp4` with its
  `.json`, `frames/<key>` folder, `index/<key>.json`, `align/<key>.npz`, `hdr|audio/<key>.json`). `classify()` maps a
  path to a class; anything not listed (and every path outside the class roots) is never touched (invariant I1).
* The *catalog* (SQLite `cache/.catalog.sqlite` in the monolith, the owner's PostgreSQL schema in the containers) keeps
  last access (touch-on-hit, flushed in batches, never atime), provenance (source path, size, mtime, decoder
  revision: orphans), pins and leases. Sizes come from a bounded walk (`scan`) each cleaner cycle.
* *Leases* protect entries in use (I3): jobs, viewer and playback sessions, builds. `acquire` and `evict` run under
  the same serialising lock (SQLite BEGIN IMMEDIATE / pg_advisory_xact_lock), so an entry is either leased or renamed
  away, never both. Eviction renames into `.trash/` (atomic for readers, I4); `purge_trash` deletes at a bounded rate.
* Readers treat every miss (ENOENT, ESTALE, parse error, lease refused) as "rebuild" (I5).
"""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

SCHEMA_VERSION = 1
CATALOG_FILE = ".catalog.sqlite"
TRASH = ".trash"
GiB = 1 << 30
MiB = 1 << 20

# Classes in eviction priority order (evicted first = first). `results` and `legacy` are never evicted automatically.
CLASSES = ("garbage", "legacy", "frames", "proxy", "signature", "probe", "index", "results")
AUTO_CLASSES = ("frames", "proxy", "signature", "probe", "index")
WEIGHTS = {"frames": 1, "proxy": 4, "signature": 16, "probe": 16, "index": 64}
LABELS = {
    "garbage": "Leftovers (temporary files, trash)",
    "legacy": "Old leftovers (before cache management)",
    "frames": "Decoded frames",
    "proxy": "MP4 playback proxies",
    "signature": "Alignment signatures",
    "probe": "HDR and audio probes",
    "index": "Frame indexes",
    "results": "Job results (PQ, alignment, captions)",
}
REBUILD = {
    "garbage": "not needed",
    "legacy": "not used by this version",
    "frames": "re-decoded on demand in seconds",
    "proxy": "re-encoded on demand in minutes",
    "signature": "rebuilt by the next comparison (full decode, minutes)",
    "probe": "re-measured on demand (seconds to minutes)",
    "index": "rebuilt on demand (full read of the file, up to 30 min)",
    "results": "not rebuildable: re-run the job",
}
FOLDERS = {"frames": "frames"}   # classes that may live on their own mount (media-inspector: per-pod emptyDir)
TTL = {"read": 120.0, "job": 120.0, "build": 300.0, "session": 600.0}
HEARTBEAT_S = 30.0
TEMP_AGE_S = 3600.0
EMERGENCY_GRACE = {"frames": 120.0, "proxy": 120.0}
EMERGENCY_GRACE_OTHER = 3600.0
INDEX_WRITE_MIN_FREE = GiB

DEFAULT_SETTINGS: dict[str, Any] = {
    "mode": "on",                      # on | dry-run | off (auto cleaning; manual cleaning always works)
    "max_total": "20%",                # managed cache cap, % of the filesystem or a size
    "max_total_cap": "200GiB",
    "budgets": {"frames": "2GiB", "proxy": "10%", "signature": "2GiB", "probe": "256MiB", "index": "1GiB"},
    "high_watermark": "15%",           # free space below this: start cleaning ...
    "low_watermark": "20%",            # ... until free space is back to this
    "floor": "5%",                     # emergency: free < max(floor, floor_min): cache writes refused
    "floor_min": "4GiB",
    "grace_s": {"frames": 600, "proxy": 7200, "signature": 86400, "probe": 86400, "index": 86400},
    "stale_days": 90,                  # index and probe entries unused this long are removed
    "pin_days": 14,                    # auto-pin of a finished PQ comparison's signatures
    "interval_s": 600,
}
MODES = ("on", "dry-run", "off")
_SIZE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(%|b|kb|mb|gb|tb|kib|mib|gib|tib|ki|mi|gi|ti|k|m|g|t)?\s*", re.I)
_UNITS = {None: 1, "b": 1, "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4, "k": 1 << 10, "m": 1 << 20,
          "g": 1 << 30, "t": 1 << 40, "ki": 1 << 10, "mi": 1 << 20, "gi": 1 << 30, "ti": 1 << 40, "kib": 1 << 10, "mib": 1 << 20, "gib": 1 << 30, "tib": 1 << 40}


class CatalogError(RuntimeError):
    """The catalog database failed; callers fail open for reads and closed for evictions."""


# ------------------------------------------------------------------------------------------------ sizes and settings
def parse_size(value: Any, total: int | None = None, label: str = "size") -> int:
    """'10%' (of `total`), '2GiB', '500 MB', 1234 (bytes) -> bytes."""
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a size such as 2GiB, 500MB or 10%")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"{label} cannot be negative")
        return int(value)
    match = _SIZE.fullmatch(str(value or ""))
    if not match:
        raise ValueError(f"{label} must be a size such as 2GiB, 500MB or 10%")
    number, unit = float(match.group(1)), (match.group(2) or "").lower() or None
    if unit == "%":
        if number > 100:
            raise ValueError(f"{label} cannot be more than 100%")
        return int(number / 100 * (total or 0))
    return int(number * _UNITS[unit])


def _is_percent(value: Any) -> bool:
    return isinstance(value, str) and value.strip().endswith("%")


def _percent(value: Any) -> float | None:
    return float(value.strip()[:-1]) if _is_percent(value) else None


def merged_settings(data: dict[str, Any] | None) -> dict[str, Any]:
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    for key, value in (data or {}).items():
        if key in ("budgets", "grace_s") and isinstance(value, dict):
            out[key].update(value)
        elif key in out:
            out[key] = value
    return out


def validate_settings(data: Any, total: int = 100 * GiB) -> dict[str, Any]:
    """Normalised settings or ValueError naming the field. `total` (filesystem size) checks the watermark order."""
    if not isinstance(data, dict):
        raise ValueError("cache settings must be an object")
    unknown = set(data) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError(f"unknown cache setting(s): {', '.join(sorted(unknown))}")
    s = merged_settings(data)
    if s["mode"] not in MODES:
        raise ValueError("mode must be on, dry-run or off")
    for key in ("max_total", "max_total_cap", "high_watermark", "low_watermark", "floor", "floor_min"):
        parse_size(s[key], total, key.replace("_", " "))
        s[key] = str(s[key]).strip() if isinstance(s[key], str) else int(s[key])
    if set(s["budgets"]) - set(AUTO_CLASSES):
        raise ValueError(f"budgets are per class: {', '.join(AUTO_CLASSES)}")
    for cls, value in s["budgets"].items():
        parse_size(value, total, f"{LABELS[cls]} limit")
        s["budgets"][cls] = str(value).strip() if isinstance(value, str) else int(value)
    if set(s["grace_s"]) - set(AUTO_CLASSES):
        raise ValueError(f"grace periods are per class: {', '.join(AUTO_CLASSES)}")
    for cls, value in s["grace_s"].items():
        if type(value) not in (int, float) or not 0 <= value <= 30 * 86400:
            raise ValueError(f"{LABELS[cls]} grace must be 0 to 2592000 seconds")
    for key, low, high in (("stale_days", 1, 3650), ("pin_days", 0, 365), ("interval_s", 60, 86400)):
        if type(s[key]) not in (int, float) or not low <= s[key] <= high:
            raise ValueError(f"{key.replace('_', ' ')} must be {low} to {high}")
    high_free = parse_size(s["high_watermark"], total)
    low_free = parse_size(s["low_watermark"], total)
    floor = _floor(s, total)
    for key in ("high_watermark", "low_watermark", "floor"):
        pct = _percent(s[key])
        if pct is not None and not 0 < pct <= 90:
            raise ValueError(f"{key.replace('_', ' ')} must be between 0% and 90% of the disk")
    if low_free <= high_free:
        raise ValueError("the low watermark (stop cleaning) must leave more free space than the high watermark (start)")
    if floor >= high_free:
        raise ValueError("the emergency floor must be below the high watermark")
    return s


def _floor(s: dict[str, Any], total: int) -> int:
    """max(floor, floor_min), where floor_min never exceeds half the high watermark (small disks and PVCs: a fixed
    4 GiB minimum would otherwise put a 20 GiB volume in permanent emergency)."""
    high = parse_size(s["high_watermark"], total)
    return max(parse_size(s["floor"], total), min(parse_size(s["floor_min"], total), high // 2))


def resolve(settings: dict[str, Any], total: int) -> dict[str, Any]:
    """Settings in bytes for a filesystem of `total` bytes."""
    s = merged_settings(settings)
    return {
        "max_total": min(parse_size(s["max_total"], total), parse_size(s["max_total_cap"], total)),
        "budgets": {cls: parse_size(v, total) for cls, v in s["budgets"].items()},
        "high_free": parse_size(s["high_watermark"], total),
        "low_free": parse_size(s["low_watermark"], total),
        "floor": _floor(s, total),
        "grace_s": {cls: float(v) for cls, v in s["grace_s"].items()},
        "stale_s": float(s["stale_days"]) * 86400,
        "pin_s": float(s["pin_days"]) * 86400,
        "interval_s": float(s["interval_s"]),
        "mode": s["mode"],
    }


def fs_stats(path: Path | str) -> dict[str, int]:
    st = os.statvfs(str(path))
    return {"total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize,
            "used": (st.f_blocks - st.f_bfree) * st.f_frsize}


# ------------------------------------------------------------------------------------------------ classification
_TEMP = re.compile(r"(\.tmp(\.|$))|(^\..+\.\d+\.\d+$)|(\.\d+\.tmp$)")


def is_temp(name: str) -> bool:
    return bool(_TEMP.search(name)) or name.endswith(".tmp.mp4")


def classify(key: str) -> str | None:
    """Class of an entry key (path relative to the cache dir); None = not managed (never touched)."""
    parts = key.split("/")
    top = parts[0]
    if TRASH in parts:
        return "garbage"
    if top == "alignment":
        return "legacy"
    if top in ("media-jobs", "pq-jobs"):
        return "results"
    if len(parts) != 2 or not parts[1] or parts[1].startswith(CATALOG_FILE):
        return None
    name = parts[1]
    if is_temp(name):
        return "garbage" if top in ("proxy", "align", "hdr", "audio", "index") else None
    if top == "frames":
        return "frames"
    if top == "proxy" and name.endswith(".mp4"):
        return "proxy"
    if top == "align" and name.endswith(".npz"):
        return "signature"
    if top in ("hdr", "audio") and name.endswith(".json"):
        return "probe"
    if top == "index" and name.endswith(".json"):
        return "index"
    return None


def _allocated(st: os.stat_result) -> int:
    blocks = getattr(st, "st_blocks", None)
    return int(blocks) * 512 if blocks is not None else int(st.st_size)


def _du(path: str, dev: int, deadline: float, counter: list[int]) -> tuple[int, int, float, float]:
    """(bytes, files, newest mtime, newest atime) of a folder, no symlinks, same filesystem."""
    total = files = 0
    mtime = atime = 0.0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    counter[0] += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_dev != dev or entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    else:
                        total += _allocated(st)
                        files += 1
                        mtime, atime = max(mtime, st.st_mtime), max(atime, st.st_atime)
        except OSError:
            continue
        if time.monotonic() > deadline:
            break
    return total, files, mtime, atime


def scan(root: Path | str, deadline_s: float = 60.0, max_entries: int = 2_000_000,
         legacy_before: float | None = None, mounts: Iterable[str] = (),
         only: Iterable[str] | None = None) -> dict[str, Any]:
    """Walk the class roots of `root` once: {"items": [...], "complete", "unmanaged": {name: bytes}, "refused": [...]}.

    Item: {key, cls, kind, bytes, files, mtime, atime, paths}. Temporary files written before `legacy_before` (the
    catalog's creation, i.e. leftovers from before cache management) are class `legacy`: manual cleaning only.
    """
    root = os.path.realpath(str(root))
    started = time.monotonic()
    deadline = started + deadline_s
    counter = [0]
    items: list[dict[str, Any]] = []
    unmanaged: dict[str, int] = {}
    refused: list[str] = []
    complete = True
    try:
        dev = os.lstat(root).st_dev
    except OSError:
        return {"items": [], "complete": True, "unmanaged": {}, "refused": [], "missing": True, "entries": 0,
                "duration_s": 0.0, "at": time.time()}

    def add(key: str, cls: str, kind: str, size: int, files: int, mtime: float, atime: float, paths: list[str]) -> None:
        if kind == "temp" and legacy_before is not None and mtime < legacy_before:
            cls = "legacy"
        items.append({"key": key, "cls": cls, "kind": kind, "bytes": size, "files": files, "mtime": mtime,
                      "atime": atime, "paths": paths})

    def over() -> bool:
        return counter[0] >= max_entries or time.monotonic() > deadline

    only = set(only) if only is not None else None
    with os.scandir(root) as top_it:
        tops = sorted(top_it, key=lambda e: e.name)
    for top in tops:
        name = top.name
        if name.startswith(CATALOG_FILE) or (only is not None and name not in only):
            continue
        try:
            tst = top.stat(follow_symlinks=False)
        except OSError:
            continue
        if top.is_symlink() or (tst.st_dev != dev and name not in mounts):
            refused.append(name)
            continue
        if not top.is_dir(follow_symlinks=False):
            unmanaged[name] = _allocated(tst)
            continue
        if over():
            complete = False
            break
        if name == TRASH:
            with os.scandir(top.path) as it:
                for sub in it:
                    if sub.is_symlink():
                        continue
                    if sub.is_dir(follow_symlinks=False):
                        with os.scandir(sub.path) as it2:
                            for item in it2:
                                rel = f"{TRASH}/{sub.name}/{item.name}"
                                if item.is_dir(follow_symlinks=False):
                                    b, f, m, a = _du(item.path, dev, deadline, counter)
                                else:
                                    st = item.stat(follow_symlinks=False)
                                    b, f, m, a = _allocated(st), 1, st.st_mtime, st.st_atime
                                add(rel, "garbage", "trash", b, f, m, a, [rel])
                    else:
                        st = sub.stat(follow_symlinks=False)
                        rel = f"{TRASH}/{sub.name}"
                        add(rel, "garbage", "trash", _allocated(st), 1, st.st_mtime, st.st_atime, [rel])
            continue
        if name == "frames":
            fdev = tst.st_dev
            with os.scandir(top.path) as it:
                for sub in it:
                    counter[0] += 1
                    if sub.is_symlink() or not sub.is_dir(follow_symlinks=False):
                        continue
                    if sub.name == TRASH:
                        b, f, m, a = _du(sub.path, fdev, deadline, counter)
                        rel = f"frames/{TRASH}"
                        add(rel, "garbage", "trash", b, f, m, a, [rel])
                        continue
                    if sub.name.startswith("."):
                        continue
                    b, f, m, a = _du(sub.path, fdev, deadline, counter)
                    st = sub.stat(follow_symlinks=False)
                    add(f"frames/{sub.name}", "frames", "entry", b, f, max(m, st.st_mtime), a, [f"frames/{sub.name}"])
                    if over():
                        complete = False
                        break
            continue
        if name in ("proxy", "align", "hdr", "audio", "index", "alignment"):
            files: dict[str, os.stat_result] = {}
            with os.scandir(top.path) as it:
                for sub in it:
                    counter[0] += 1
                    if sub.is_symlink():
                        continue
                    try:
                        st = sub.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_dev != dev:
                        continue
                    if sub.is_dir(follow_symlinks=False):
                        if name == "alignment":
                            b, f, m, a = _du(sub.path, dev, deadline, counter)
                            add(f"alignment/{sub.name}", "legacy", "legacy", b, f, m, a, [f"alignment/{sub.name}"])
                        continue
                    files[sub.name] = st
            for fname, st in sorted(files.items()):
                rel = f"{name}/{fname}"
                size, m, a = _allocated(st), st.st_mtime, st.st_atime
                if name == "alignment":
                    add(rel, "legacy", "legacy", size, 1, m, a, [rel])
                elif is_temp(fname):
                    add(rel, "garbage", "temp", size, 1, m, a, [rel])
                elif name == "proxy" and fname.endswith(".mp4"):
                    meta = fname[:-4] + ".json"
                    paths = [rel] + ([f"proxy/{meta}"] if meta in files else [])
                    extra = files.get(meta)
                    add(rel, "proxy", "entry", size + (_allocated(extra) if extra else 0), len(paths),
                        max(m, extra.st_mtime if extra else 0), a, paths)
                elif name == "proxy" and fname.endswith(".json"):
                    if fname[:-5] + ".mp4" not in files:  # meta of a proxy that is gone (or not published yet)
                        add(rel, "garbage", "temp", size, 1, m, a, [rel])
                else:
                    cls = classify(rel)
                    if cls:
                        add(rel, cls, "entry", size, 1, m, a, [rel])
                    else:
                        unmanaged[rel] = unmanaged.get(rel, 0) + size
            continue
        if name == "media-jobs":
            with os.scandir(top.path) as it:
                for sub in it:
                    counter[0] += 1
                    if sub.is_file(follow_symlinks=False) and re.fullmatch(r"[0-9a-f]{64}\.json", sub.name):
                        st = sub.stat(follow_symlinks=False)
                        key = sub.name[:-5]
                        paths = [f"media-jobs/{sub.name}"]
                        size, nfiles = _allocated(st), 1
                        art = os.path.join(top.path, "artifacts", key)
                        if os.path.isdir(art) and not os.path.islink(art):
                            b, f, _, _ = _du(art, dev, deadline, counter)
                            size, nfiles = size + b, nfiles + f
                            paths.append(f"media-jobs/artifacts/{key}")
                        add(paths[0], "results", "media-job", size, nfiles, st.st_mtime, st.st_atime, paths)
            continue
        if name == "pq-jobs":
            with os.scandir(top.path) as it:
                found = {sub.name: sub.stat(follow_symlinks=False) for sub in it if sub.is_file(follow_symlinks=False)}
            for fname, st in sorted(found.items()):
                if fname.endswith(".meta.json"):
                    job = fname[:-10]
                    paths = [f"pq-jobs/{fname}"]
                    size = _allocated(st)
                    result = found.get(f"{job}.result.json")
                    if result:
                        paths.append(f"pq-jobs/{job}.result.json")
                        size += _allocated(result)
                    add(paths[0], "results", "pq-job", size, len(paths), st.st_mtime, st.st_atime, paths)
            continue
        b, _, _, _ = _du(top.path, dev, deadline, counter)
        unmanaged[name] = b
    if over():
        complete = False
    return {"items": items, "complete": complete, "unmanaged": unmanaged, "refused": refused, "entries": counter[0],
            "duration_s": round(time.monotonic() - started, 3), "at": time.time()}


# ------------------------------------------------------------------------------------------------ backends
DDL = {
    "sqlite": [
        "CREATE TABLE IF NOT EXISTS cache_meta (k TEXT PRIMARY KEY, v TEXT)",
        "CREATE TABLE IF NOT EXISTS cache_entries (key TEXT PRIMARY KEY, cls TEXT, bytes INTEGER DEFAULT 0, "
        "files INTEGER DEFAULT 0, created REAL, last_access REAL, hits INTEGER DEFAULT 0, source TEXT, "
        "source_size INTEGER, source_mtime_ns INTEGER, rev TEXT, state TEXT DEFAULT 'ready', "
        "generation INTEGER DEFAULT 0, pinned_until REAL, pin_reason TEXT)",
        "CREATE INDEX IF NOT EXISTS cache_entries_source ON cache_entries (source)",
        "CREATE TABLE IF NOT EXISTS cache_leases (key TEXT, holder TEXT, kind TEXT, expires REAL, "
        "PRIMARY KEY (key, holder))",
        "CREATE TABLE IF NOT EXISTS cache_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, action TEXT, "
        "cls TEXT, key TEXT, bytes INTEGER, reason TEXT, actor TEXT, detail TEXT)",
        "CREATE TABLE IF NOT EXISTS cache_stats (day INTEGER, cls TEXT, hits INTEGER DEFAULT 0, "
        "misses INTEGER DEFAULT 0, PRIMARY KEY (day, cls))",
    ],
    "postgresql": [
        "CREATE TABLE IF NOT EXISTS cache_meta (k text PRIMARY KEY, v text)",
        "CREATE TABLE IF NOT EXISTS cache_entries (key text PRIMARY KEY, cls text, bytes bigint DEFAULT 0, "
        "files bigint DEFAULT 0, created double precision, last_access double precision, hits bigint DEFAULT 0, "
        "source text, source_size bigint, source_mtime_ns bigint, rev text, state text DEFAULT 'ready', "
        "generation bigint DEFAULT 0, pinned_until double precision, pin_reason text)",
        "CREATE INDEX IF NOT EXISTS cache_entries_source ON cache_entries (source)",
        "CREATE TABLE IF NOT EXISTS cache_leases (key text, holder text, kind text, expires double precision, "
        "PRIMARY KEY (key, holder))",
        "CREATE TABLE IF NOT EXISTS cache_events (id bigserial PRIMARY KEY, ts double precision, action text, "
        "cls text, key text, bytes bigint, reason text, actor text, detail text)",
        "CREATE TABLE IF NOT EXISTS cache_stats (day bigint, cls text, hits bigint DEFAULT 0, misses bigint DEFAULT 0, "
        "PRIMARY KEY (day, cls))",
    ],
}


class _Cursor:
    def __init__(self, raw: Any, dialect: str) -> None:
        self.raw, self.dialect = raw, dialect

    def q(self, sql: str, params: Iterable[Any] = ()) -> list[tuple]:
        if self.dialect == "postgresql":
            sql = sql.replace("?", "%s")
        cur = self.raw.execute(sql, tuple(params))
        return list(cur.fetchall()) if cur.description else []

    def many(self, sql: str, rows: list[tuple]) -> None:
        if not rows:
            return
        if self.dialect == "postgresql":
            with self.raw.cursor() as cur:
                cur.executemany(sql.replace("?", "%s"), rows)
        else:
            self.raw.executemany(sql, rows)


class SqliteBackend:
    """One connection per catalog (WAL, local disk only), serialised in-process by a lock and across processes by
    BEGIN IMMEDIATE (the main process and the worker subprocesses share the file)."""

    dialect = "sqlite"

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self.lock = threading.RLock()
        self.conn: sqlite3.Connection | None = None
        self.pid = os.getpid()

    def _connect(self) -> sqlite3.Connection:
        if self.conn is None or self.pid != os.getpid():
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self.conn, self.pid = conn, os.getpid()
        return self.conn

    @contextmanager
    def tx(self, write: bool = True) -> Iterator[_Cursor]:
        with self.lock:
            try:
                conn = self._connect()
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            except sqlite3.Error as exc:
                raise CatalogError(f"cache catalog unavailable: {exc}") from exc
            try:
                yield _Cursor(conn, "sqlite")
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise CatalogError(f"cache catalog error: {exc}") from exc
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def ensure(self) -> None:
        with self.tx() as c:
            for stmt in DDL["sqlite"]:
                c.q(stmt)

    def close(self) -> None:
        with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None


class PgBackend:
    """The owner's PostgreSQL schema (containers). `connect()` returns a psycopg connection (autocommit off is set
    here); every transaction takes pg_advisory_xact_lock(lock_id), the cluster-wide equivalent of BEGIN IMMEDIATE."""

    dialect = "postgresql"

    def __init__(self, connect: Callable[[], Any], lock_id: int = 7240024) -> None:
        self.connect, self.lock_id = connect, int(lock_id)
        self.lock = threading.Lock()
        self.conn: Any = None

    @classmethod
    def from_url(cls, url: str, schema: str = "public", lock_id: int | None = None) -> "PgBackend":
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid schema {schema!r}")

        def connect() -> Any:
            import psycopg  # containers only
            return psycopg.connect(url, connect_timeout=5, options=f"-c search_path={schema}")

        return cls(connect, lock_id if lock_id is not None else 7240024 + (sum(schema.encode()) % 1000))

    @contextmanager
    def tx(self, write: bool = True) -> Iterator[_Cursor]:
        with self.lock:
            try:
                if self.conn is None or getattr(self.conn, "closed", False):
                    self.conn = self.connect()
                conn = self.conn
                if write:
                    conn.execute("SELECT pg_advisory_xact_lock(%s)", (self.lock_id,))
            except Exception as exc:  # psycopg errors are not importable here
                self._drop()
                raise CatalogError(f"cache catalog unavailable: {exc}") from exc
            try:
                yield _Cursor(conn, "postgresql")
                conn.commit()
            except CatalogError:
                self._rollback()
                raise
            except (OSError, ValueError, KeyError):
                self._rollback()
                raise
            except Exception as exc:
                self._rollback()
                if type(exc).__module__.startswith("psycopg"):
                    self._drop()
                    raise CatalogError(f"cache catalog error: {exc}") from exc
                raise

    def _rollback(self) -> None:
        try:
            self.conn.rollback()
        except Exception:
            self._drop()

    def _drop(self) -> None:
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def ensure(self) -> None:
        with self.tx() as c:
            for stmt in DDL["postgresql"]:
                c.q(stmt)

    def close(self) -> None:
        with self.lock:
            self._drop()


# ------------------------------------------------------------------------------------------------ catalog
def _holder(purpose: str) -> str:
    return f"{purpose}@{socket.gethostname()}:{os.getpid()}"


def holder_label(holder: str) -> str:
    purpose = holder.split("@", 1)[0]
    kind, _, detail = purpose.partition(":")
    names = {"viewer": "frame viewer", "playback": "proxy playback", "pq": "PQ comparison", "align": "alignment job",
             "captions": "caption job", "report": "PQ report", "build": "build", "proxy": "proxy build",
             "index": "index build", "signature": "signature build", "decoder": "frame decoder"}
    label = names.get(kind, kind)
    return f"{label} {detail}".strip()


class Catalog:
    """Leases, touches, provenance, pins and eviction over one cache dir. Thread safe; one per process per dir
    (`catalog_for`). `local` routes some classes (the per-pod frames emptyDir in media-inspector) to another catalog."""

    def __init__(self, root: Path | str, backend: Any = None, revision: Callable[[], str | None] | None = None,
                 local: dict[str, "Catalog"] | None = None, clock: Callable[[], float] = time.time,
                 mounts: Iterable[str] = (), fs_path: Path | str | None = None) -> None:
        self.root = Path(root)
        self.mounts = tuple(mounts)
        self.fs_path = str(fs_path) if fs_path is not None else None
        self.root.mkdir(parents=True, exist_ok=True)
        self.real = os.path.realpath(str(self.root))
        self.dev = os.lstat(self.real).st_dev
        self.backend = backend or SqliteBackend(self.root / CATALOG_FILE)
        self.revision = revision or (lambda: None)
        self.local = dict(local or {})
        self.clock = clock
        self.mutex = threading.RLock()
        self._leases: dict[tuple[str, str], float] = {}
        self._touch: dict[str, list[float]] = {}
        self._misses: dict[str, int] = {}
        self.counters: dict[str, dict[str, int]] = {"hits": {}, "misses": {}}
        self.created_at = clock()
        self._fs: tuple[float, dict[str, int]] | None = None
        self._last_flush = clock()
        self.listeners: list[Callable[[str], None]] = []   # signal(key) -> cleaner wake-up
        self.errors = 0
        self.last_error = ""
        self.floor_bytes: Callable[[dict[str, int]], int] = lambda fs: resolve({}, fs["total"])["floor"]
        self.ensure()

    # ---------------------------------------------------------------- plumbing
    def ensure(self) -> None:
        try:
            self.backend.ensure()
            with self.backend.tx() as c:
                rows = c.q("SELECT v FROM cache_meta WHERE k='created_at'")
                if rows:
                    self.created_at = float(rows[0][0])
                else:
                    c.q("INSERT INTO cache_meta (k, v) VALUES ('created_at', ?)", (repr(self.created_at),))
                    c.q("INSERT INTO cache_meta (k, v) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
        except CatalogError as exc:
            self._error(exc)

    def get_meta(self, key: str) -> str | None:
        with self.backend.tx(write=False) as c:
            rows = c.q("SELECT v FROM cache_meta WHERE k=?", (key,))
        return rows[0][0] if rows else None

    def put_meta(self, key: str, value: str, ttl: float | None = None) -> None:
        with self.backend.tx() as c:
            c.q("INSERT INTO cache_meta (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (key, value))
            if ttl is not None:  # expiring keys (plans): "<key>@expires" companion row
                c.q("INSERT INTO cache_meta (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v",
                    (key + "@expires", repr(self.clock() + ttl)))
                rows = c.q("SELECT k, v FROM cache_meta WHERE k LIKE ?", ("%@expires",))
                for k, v in rows:
                    if float(v) < self.clock():
                        c.q("DELETE FROM cache_meta WHERE k=? OR k=?", (k, k[: -len("@expires")]))

    def take_meta(self, key: str) -> str | None:
        """Read and delete (a plan runs once), honouring the expiry written by put_meta."""
        with self.backend.tx() as c:
            rows = c.q("SELECT v FROM cache_meta WHERE k=?", (key,))
            exp = c.q("SELECT v FROM cache_meta WHERE k=?", (key + "@expires",))
            c.q("DELETE FROM cache_meta WHERE k=? OR k=?", (key, key + "@expires"))
        if not rows or (exp and float(exp[0][0]) < self.clock()):
            return None
        return rows[0][0]

    def _error(self, exc: Exception) -> None:
        self.errors += 1
        self.last_error = str(exc)[:300]

    def _route(self, key: str) -> "Catalog":
        cls = classify(key)
        return self.local.get(cls, self) if cls else self

    def path(self, key: str) -> Path:
        return self.root / key

    def safe_path(self, rel: str) -> str:
        """Absolute path of `rel` inside the cache dir; refuses traversal, symlinks and other filesystems (I1)."""
        if not rel or rel.startswith("/") or ".." in rel.split("/") or "\\" in rel:
            raise ValueError(f"refused path {rel!r}")
        full = os.path.join(self.real, rel)
        parent = os.path.realpath(os.path.dirname(full))
        if parent != self.real and not parent.startswith(self.real + os.sep):
            raise ValueError(f"refused path {rel!r}: outside the cache")
        st = os.lstat(full)
        if os.path.islink(full):
            raise ValueError(f"refused path {rel!r}: symbolic link")
        if st.st_dev != self.dev_of(rel):
            raise ValueError(f"refused path {rel!r}: another filesystem")
        return full

    def dev_of(self, rel: str) -> int:
        top = rel.split("/", 1)[0]
        if top in self.mounts:
            return os.lstat(os.path.join(self.real, top)).st_dev
        return self.dev

    def trash_dir(self, rel: str, cls: str) -> str:
        """Trash on the same filesystem as `rel` (rename must not cross a mount)."""
        top = rel.split("/", 1)[0]
        if top in self.mounts:
            return os.path.join(self.real, top, TRASH, cls)
        return os.path.join(self.real, TRASH, cls)

    def signal(self, key: str = "") -> None:
        for listener in list(self.listeners):
            try:
                listener(key)
            except Exception:
                pass

    def _count(self, what: str, cls: str | None) -> None:
        bucket = self.counters[what]
        bucket[cls or "?"] = bucket.get(cls or "?", 0) + 1

    # ---------------------------------------------------------------- leases and touches
    def acquire(self, key: str, kind: str = "read", holder: str | None = None, ttl: float | None = None,
                must_exist: bool = True) -> bool:
        """Lease `key` for `ttl` s. False = miss (absent, or absent while must_exist): the caller rebuilds.
        A catalog failure fails open (True when the file exists): reads must never break because of the catalog."""
        target = self._route(key)
        if target is not self:
            return target.acquire(key, kind, holder, ttl, must_exist)
        holder = holder or _holder(kind)
        ttl = float(ttl or TTL.get(kind, 120.0))
        now = self.clock()
        cls = classify(key)
        path = self.path(key)
        known = self._leases.get((key, holder))
        if known is not None and known - now > ttl / 2:
            if not must_exist or os.path.lexists(path):
                self._note_hit(key, cls, now)
                return True
        try:
            with self.mutex, self.backend.tx() as c:
                exists = os.path.lexists(path)
                if must_exist and not exists:
                    self._leases.pop((key, holder), None)
                    self._miss(cls)
                    return False
                c.q("INSERT INTO cache_entries (key, cls, created, last_access, state) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (key) DO UPDATE SET last_access = CASE WHEN cache_entries.last_access IS NULL OR "
                    "cache_entries.last_access < excluded.last_access THEN excluded.last_access "
                    "ELSE cache_entries.last_access END",
                    (key, cls, now, now, "ready" if exists else "building"))
                c.q("INSERT INTO cache_leases (key, holder, kind, expires) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (key, holder) DO UPDATE SET expires = excluded.expires, kind = excluded.kind",
                    (key, holder, kind, now + ttl))
            self._leases[(key, holder)] = now + ttl
            if exists:
                self._note_hit(key, cls, now)
            return True
        except CatalogError as exc:
            self._error(exc)
            return os.path.lexists(path) or not must_exist

    def release(self, key: str, holder: str | None = None, kind: str = "read") -> None:
        target = self._route(key)
        if target is not self:
            return target.release(key, holder, kind)
        holder = holder or _holder(kind)
        self._leases.pop((key, holder), None)
        try:
            with self.backend.tx() as c:
                c.q("DELETE FROM cache_leases WHERE key=? AND holder=?", (key, holder))
                c.q("UPDATE cache_entries SET last_access=? WHERE key=? AND (last_access IS NULL OR last_access<?)",
                    (self.clock(), key, self.clock()))
        except CatalogError as exc:
            self._error(exc)

    @contextmanager
    def lease(self, key: str, kind: str = "read", holder: str | None = None, ttl: float | None = None,
              must_exist: bool = True) -> Iterator[bool]:
        got = self.acquire(key, kind, holder, ttl, must_exist)
        try:
            yield got
        finally:
            if got:
                self.release(key, holder, kind)

    def renew_holder(self, holder: str, ttl: float = TTL["job"]) -> int:
        """Heartbeat of a job: extend every lease of `holder`."""
        try:
            with self.backend.tx() as c:
                now = self.clock()
                c.q("UPDATE cache_leases SET expires=? WHERE holder=?", (now + ttl, holder))
                rows = c.q("SELECT key FROM cache_leases WHERE holder=?", (holder,))
            for (key,) in rows:
                self._leases[(key, holder)] = now + ttl
            for sub in set(self.local.values()):
                sub.renew_holder(holder, ttl)
            return len(rows)
        except CatalogError as exc:
            self._error(exc)
            return 0

    def held_by(self, holder: str) -> list[str]:
        try:
            with self.backend.tx(write=False) as c:
                return [r[0] for r in c.q("SELECT key FROM cache_leases WHERE holder=?", (holder,))]
        except CatalogError as exc:
            self._error(exc)
            return []

    def release_holder(self, holder: str) -> None:
        for (key, h) in list(self._leases):
            if h == holder:
                self._leases.pop((key, h), None)
        try:
            with self.backend.tx() as c:
                c.q("DELETE FROM cache_leases WHERE holder=?", (holder,))
        except CatalogError as exc:
            self._error(exc)
        for sub in set(self.local.values()):
            sub.release_holder(holder)

    def touch(self, key: str) -> None:
        """A cache hit (no lease): recorded in memory, flushed in one batch every minute."""
        target = self._route(key)
        if target is not self:
            return target.touch(key)
        self._note_hit(key, classify(key), self.clock())

    def miss(self, key: str) -> None:
        target = self._route(key)
        if target is not self:
            return target.miss(key)
        self._miss(classify(key))

    def _note_hit(self, key: str, cls: str | None, now: float) -> None:
        with self.mutex:
            item = self._touch.setdefault(key, [now, 0.0])
            item[0] = max(item[0], now)
            item[1] += 1
        self._count("hits", cls)
        if now - self._last_flush > 60:
            self.flush()

    def _miss(self, cls: str | None) -> None:
        with self.mutex:
            self._misses[cls or "?"] = self._misses.get(cls or "?", 0) + 1
        self._count("misses", cls)

    def flush(self) -> None:
        with self.mutex:
            touches, self._touch = self._touch, {}
            misses, self._misses = self._misses, {}
            self._last_flush = self.clock()
        if not touches and not misses:
            return
        day = int(self.clock() // 86400)
        per_class: dict[str, list[int]] = {}
        for key, (at, hits) in touches.items():
            per_class.setdefault(classify(key) or "?", [0, 0])[0] += int(hits)
        for cls, count in misses.items():
            per_class.setdefault(cls, [0, 0])[1] += count
        try:
            with self.backend.tx() as c:
                c.many("INSERT INTO cache_entries (key, cls, created, last_access, hits) VALUES (?, ?, ?, ?, ?) "
                       "ON CONFLICT (key) DO UPDATE SET hits = cache_entries.hits + excluded.hits, last_access = "
                       "CASE WHEN cache_entries.last_access IS NULL OR cache_entries.last_access < excluded.last_access "
                       "THEN excluded.last_access ELSE cache_entries.last_access END",
                       [(key, classify(key), at, at, int(hits)) for key, (at, hits) in touches.items()])
                c.many("INSERT INTO cache_stats (day, cls, hits, misses) VALUES (?, ?, ?, ?) ON CONFLICT (day, cls) "
                       "DO UPDATE SET hits = cache_stats.hits + excluded.hits, misses = cache_stats.misses + "
                       "excluded.misses", [(day, cls, v[0], v[1]) for cls, v in per_class.items()])
        except CatalogError as exc:
            self._error(exc)
        for sub in set(self.local.values()):
            sub.flush()

    # ---------------------------------------------------------------- provenance, pins
    def note(self, key: str, source: Path | str | None = None, rev: str | None = None) -> None:
        """A writer published `key` (built from `source` with decoder revision `rev`)."""
        target = self._route(key)
        if target is not self:
            return target.note(key, source, rev)
        now = self.clock()
        size = mtime = None
        if source is not None:
            try:
                st = os.stat(source)
                size, mtime = st.st_size, st.st_mtime_ns
            except OSError:
                pass
        try:
            with self.backend.tx() as c:
                c.q("INSERT INTO cache_entries (key, cls, created, last_access, source, source_size, source_mtime_ns, "
                    "rev, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ready') ON CONFLICT (key) DO UPDATE SET "
                    "source=excluded.source, source_size=excluded.source_size, source_mtime_ns=excluded.source_mtime_ns,"
                    " rev=excluded.rev, state='ready', last_access=excluded.last_access",
                    (key, classify(key), now, now, str(source) if source is not None else None, size, mtime, rev))
        except CatalogError as exc:
            self._error(exc)
        self.signal(key)

    def pin(self, keys: Iterable[str], until: float | None, reason: str) -> int:
        """Pin entries (until=None: no expiry). Pins of a longer duration are kept."""
        keys = list(keys)
        count = 0
        groups: dict[int, list[str]] = {}
        for key in keys:
            target = self._route(key)
            groups.setdefault(id(target), []).append(key)
        for keys_of in groups.values():
            target = self._route(keys_of[0])
            try:
                with target.backend.tx() as c:
                    for key in keys_of:
                        value = until if until is not None else 1e18
                        c.q("INSERT INTO cache_entries (key, cls, created, last_access, pinned_until, pin_reason) "
                            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET pinned_until = CASE WHEN "
                            "cache_entries.pinned_until IS NULL OR cache_entries.pinned_until < excluded.pinned_until "
                            "THEN excluded.pinned_until ELSE cache_entries.pinned_until END, pin_reason = "
                            "excluded.pin_reason", (key, classify(key), self.clock(), self.clock(), value, reason[:200]))
                        count += 1
            except CatalogError as exc:
                self._error(exc)
        return count

    def unpin(self, keys: Iterable[str]) -> int:
        count = 0
        for key in keys:
            target = self._route(key)
            try:
                with target.backend.tx() as c:
                    c.q("UPDATE cache_entries SET pinned_until=NULL, pin_reason=NULL WHERE key=?", (key,))
                    count += 1
            except CatalogError as exc:
                self._error(exc)
        return count

    def keys_for_source(self, source: str) -> list[str]:
        out: list[str] = []
        for target in [self, *set(self.local.values())]:
            try:
                with target.backend.tx(write=False) as c:
                    out += [r[0] for r in c.q("SELECT key FROM cache_entries WHERE source=?", (source,))]
            except CatalogError as exc:
                self._error(exc)
        return sorted(set(out))

    def rows(self, keys: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        cols = ("key", "cls", "bytes", "files", "created", "last_access", "hits", "source", "source_size",
                "source_mtime_ns", "rev", "state", "generation", "pinned_until", "pin_reason")
        with self.backend.tx(write=False) as c:
            rows = c.q(f"SELECT {', '.join(cols)} FROM cache_entries")
        out = {r[0]: dict(zip(cols, r)) for r in rows}
        if keys is not None:
            wanted = set(keys)
            out = {k: v for k, v in out.items() if k in wanted}
        return out

    def leases(self) -> dict[str, list[dict[str, Any]]]:
        now = self.clock()
        with self.backend.tx(write=False) as c:
            rows = c.q("SELECT key, holder, kind, expires FROM cache_leases WHERE expires > ?", (now,))
        out: dict[str, list[dict[str, Any]]] = {}
        for key, holder, kind, expires in rows:
            out.setdefault(key, []).append({"holder": holder, "kind": kind, "expires": expires,
                                            "label": holder_label(holder)})
        return out

    # ---------------------------------------------------------------- free space and write admission
    def fs(self, max_age: float = 2.0) -> dict[str, int]:
        now = time.monotonic()
        if self._fs is None or now - self._fs[0] > max_age:
            self._fs = (now, fs_stats(self.fs_path or self.real))
        return self._fs[1]

    def writes_allowed(self, cls: str, need: int = 0) -> tuple[bool, str]:
        """Free-space check before a cache write (I7): refused below the emergency floor (index files only below
        1 GiB), and when `need` bytes would take the disk below the floor."""
        try:
            fs = self.fs()
        except OSError:
            return True, ""
        floor = self.floor_bytes(fs)
        free = fs["free"]
        if cls == "index":
            return (free >= INDEX_WRITE_MIN_FREE, "" if free >= INDEX_WRITE_MIN_FREE else
                    f"only {free / GiB:.1f} GiB free on the cache disk")
        if free < floor or free - need < floor:
            return False, (f"not enough disk space for the {LABELS.get(cls, cls).lower()} cache "
                           f"({free / GiB:.1f} GiB free, {floor / GiB:.1f} GiB kept for captures and the database)")
        return True, ""

    # ---------------------------------------------------------------- eviction
    def evict(self, item: dict[str, Any], reason: str, actor: str, grace: float = 0.0, include_pinned: bool = False,
              expect_access: float | None = None) -> tuple[bool, str]:
        """Rename `item` (a scan item) into .trash under the catalog lock; (done, why-not)."""
        key = item["key"]
        target = self._route(key)
        if target is not self:
            return target.evict(item, reason, actor, grace, include_pinned, expect_access)
        now = self.clock()
        try:
            with self.mutex, self.backend.tx() as c:
                leases = c.q("SELECT holder FROM cache_leases WHERE key=? AND expires>?", (key, now))
                if leases:
                    return False, "in use by " + ", ".join(sorted({holder_label(h[0]) for h in leases}))
                rows = c.q("SELECT last_access, pinned_until, pin_reason, generation, state FROM cache_entries "
                           "WHERE key=?", (key,))
                last, pinned, pin_reason, generation, _state = rows[0] if rows else (None, None, None, 0, None)
                if pinned and pinned > now and not include_pinned:
                    return False, f"pinned ({pin_reason or 'kept'})"
                last = max(last or 0.0, item.get("mtime") or 0.0)
                if grace and now - last < grace:
                    return False, f"used {_ago(now - last)} ago"
                if expect_access is not None and last > expect_access + 1:
                    return False, "used since the preview"
                cls = item["cls"]
                token = f"{int(generation or 0) + 1}.{uuid.uuid4().hex[:8]}"
                moved = 0
                for rel in item["paths"]:
                    try:
                        src = self.safe_path(rel)
                    except FileNotFoundError:
                        continue
                    if TRASH in rel.split("/"):
                        continue  # already in the trash: purge_trash removes it
                    dest_dir = self.trash_dir(rel, cls)
                    os.makedirs(dest_dir, exist_ok=True)
                    os.rename(src, os.path.join(dest_dir, f"{os.path.basename(rel)}.{token}"))
                    moved += 1
                c.q("DELETE FROM cache_entries WHERE key=?", (key,))
                c.q("INSERT INTO cache_events (ts, action, cls, key, bytes, reason, actor, detail) "
                    "VALUES (?, 'evict', ?, ?, ?, ?, ?, ?)", (now, cls, key, int(item.get("bytes") or 0), reason, actor,
                                                              json.dumps({"files": moved})))
            for (k, h) in list(self._leases):
                if k == key:
                    self._leases.pop((k, h), None)
            return True, ""
        except FileNotFoundError:
            return False, "already gone"
        except (OSError, ValueError) as exc:
            return False, f"refused: {exc}"[:200]
        except CatalogError as exc:
            self._error(exc)
            return False, "catalog unavailable"

    def event(self, action: str, reason: str = "", actor: str = "cleaner", cls: str = "", key: str = "",
              size: int = 0, detail: Any = None) -> None:
        try:
            with self.backend.tx() as c:
                c.q("INSERT INTO cache_events (ts, action, cls, key, bytes, reason, actor, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (self.clock(), action, cls, key, int(size), reason, actor, json.dumps(detail) if detail else None))
        except CatalogError as exc:
            self._error(exc)

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        cols = ("ts", "action", "cls", "key", "bytes", "reason", "actor", "detail")
        with self.backend.tx(write=False) as c:
            rows = c.q(f"SELECT {', '.join(cols)} FROM cache_events ORDER BY id DESC LIMIT ?", (int(limit),))
        out = []
        for r in rows:
            item = dict(zip(cols, r))
            try:
                item["detail"] = json.loads(item["detail"]) if item["detail"] else None
            except ValueError:
                pass
            out.append(item)
        return out

    def stats(self, days: int = 7) -> dict[str, dict[str, int]]:
        since = int(self.clock() // 86400) - days + 1
        with self.backend.tx(write=False) as c:
            rows = c.q("SELECT cls, SUM(hits), SUM(misses) FROM cache_stats WHERE day>=? GROUP BY cls", (since,))
        return {r[0]: {"hits": int(r[1] or 0), "misses": int(r[2] or 0)} for r in rows}

    def reconcile(self, items: list[dict[str, Any]], complete: bool) -> dict[str, int]:
        """Rows for untracked files (legacy: last access = max(atime, mtime), provenance unknown), sizes refreshed,
        rows of vanished files without a live lease dropped (only after a complete walk)."""
        now = self.clock()
        added = dropped = 0
        try:
            with self.backend.tx() as c:
                known = {r[0]: r[1] for r in c.q("SELECT key, state FROM cache_entries")}
                leased = {r[0] for r in c.q("SELECT key FROM cache_leases WHERE expires>?", (now,))}
                new_rows, sizes = [], []
                for item in items:
                    if item["cls"] in ("garbage", "results"):
                        continue
                    if item["key"] not in known:
                        new_rows.append((item["key"], item["cls"], item["mtime"],
                                         max(item.get("atime") or 0, item["mtime"]), item["bytes"], item["files"]))
                    else:
                        sizes.append((item["bytes"], item["files"], item["key"]))
                c.many("INSERT INTO cache_entries (key, cls, created, last_access, bytes, files, state) "
                       "VALUES (?, ?, ?, ?, ?, ?, 'ready') ON CONFLICT (key) DO NOTHING", new_rows)
                c.many("UPDATE cache_entries SET bytes=?, files=?, state='ready' WHERE key=?", sizes)
                added = len(new_rows)
                if complete:
                    present = {item["key"] for item in items}
                    gone = [(k,) for k in known if k not in present and k not in leased
                            and classify(k) in self._managed_classes()]
                    c.many("DELETE FROM cache_entries WHERE key=?", gone)
                    dropped = len(gone)
                c.q("DELETE FROM cache_leases WHERE expires < ?", (now - 3600,))
                c.q("DELETE FROM cache_stats WHERE day < ?", (int(now // 86400) - 60,))
                rows = c.q("SELECT MAX(id) FROM cache_events")
                if rows and rows[0][0]:
                    c.q("DELETE FROM cache_events WHERE id < ?", (int(rows[0][0]) - 2000,))
        except CatalogError as exc:
            self._error(exc)
        return {"added": added, "dropped": dropped}

    def _managed_classes(self) -> set[str]:
        local = set(self.local)
        return {c for c in CLASSES if c not in local}


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.0f} d"


class NullCatalog:
    """Cache management switched off (CACHECTL=off): everything is allowed, nothing is recorded."""

    created_at = 0.0
    local: dict[str, Any] = {}
    listeners: list[Callable[[str], None]] = []

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def acquire(self, key: str, kind: str = "read", holder: str | None = None, ttl: float | None = None,
                must_exist: bool = True) -> bool:
        return os.path.lexists(self.root / key) or not must_exist

    @contextmanager
    def lease(self, key: str, *args: Any, **kwargs: Any) -> Iterator[bool]:
        yield self.acquire(key, *args, **kwargs)

    def writes_allowed(self, cls: str, need: int = 0) -> tuple[bool, str]:
        return True, ""

    def __getattr__(self, name: str) -> Callable[..., Any]:
        return lambda *args, **kwargs: None


# ------------------------------------------------------------------------------------------------ process registry
_REGISTRY: dict[str, Any] = {}
_REGISTRY_LOCK = threading.Lock()
_REVISION: Callable[[], str | None] = lambda: None


def set_revision(fn: Callable[[], str | None]) -> None:
    global _REVISION
    _REVISION = fn


def register(root: Path | str, catalog: Any) -> Any:
    with _REGISTRY_LOCK:
        _REGISTRY[os.path.realpath(str(root))] = catalog
    return catalog


def _backend_from_env(root: Path) -> Any:
    kind = os.environ.get("CACHECTL_BACKEND", "sqlite").strip().lower()
    if kind in ("postgresql", "postgres", "pg"):
        return PgBackend.from_url(os.environ["CACHECTL_DB_URL"], os.environ.get("CACHECTL_DB_SCHEMA", "public"))
    return SqliteBackend(root / CATALOG_FILE)


def catalog_for(root: Path | str | None) -> Any:
    """The process-wide catalog of a cache dir (created on first use; worker subprocesses build their own from the
    same environment). CACHECTL=off gives a NullCatalog."""
    if root is None:
        return None
    real = os.path.realpath(str(root))
    with _REGISTRY_LOCK:
        found = _REGISTRY.get(real)
        if found is not None and getattr(found, "_pid", os.getpid()) == os.getpid():
            return found
    if os.environ.get("CACHECTL", "on").strip().lower() in ("off", "0", "false", "no"):
        cat: Any = NullCatalog(root)
    elif os.environ.get("CACHECTL_BACKEND", "").strip().lower() == "remote":
        cat = RemoteCatalog(root, os.environ["CACHECTL_OWNER_URL"])
    else:
        try:
            local = {}
            for cls in filter(None, (c.strip() for c in os.environ.get("CACHECTL_LOCAL_CLASSES", "").split(","))):
                folder = FOLDERS.get(cls)
                if folder:
                    local[cls] = Catalog(root, SqliteBackend(Path(root) / folder / CATALOG_FILE),
                                         revision=lambda: _REVISION(), mounts=(folder,), fs_path=Path(root) / folder)
            cat = Catalog(root, _backend_from_env(Path(root)), revision=lambda: _REVISION(), local=local,
                          mounts=tuple(FOLDERS[c] for c in local))
        except (OSError, KeyError, ValueError, CatalogError):
            cat = NullCatalog(root)
    cat._pid = os.getpid()
    with _REGISTRY_LOCK:
        existing = _REGISTRY.get(real)
        if existing is not None and getattr(existing, "_pid", 0) == os.getpid():
            backend = getattr(cat, "backend", None)
            if backend is not None:
                backend.close()
            return existing  # another thread registered it meanwhile
        _REGISTRY[real] = cat
        return cat


def reset_registry() -> None:
    with _REGISTRY_LOCK:
        for cat in _REGISTRY.values():
            backend = getattr(cat, "backend", None)
            if backend is not None:
                backend.close()
        _REGISTRY.clear()


# ------------------------------------------------------------------------------------------------ jobs (worker side)
class _Job:
    def __init__(self, holder: str, pin_s: float, reason: str) -> None:
        self.holder, self.pin_s, self.reason = holder, pin_s, reason
        self.used: dict[str, set[str]] = {}       # cache root -> keys
        self.stop = threading.Event()


_JOB: _Job | None = None


def current_job() -> _Job | None:
    return _JOB


@contextmanager
def job_scope(spec: dict[str, Any] | None) -> Iterator[None]:
    """A worker job (PQ comparison, alignment, report): every cache entry it reads through `use()` is leased by the
    job (heartbeat every 30 s, TTL 120 s), and on success optionally pinned for `pin_days`."""
    global _JOB
    if not spec or not spec.get("holder"):
        yield
        return
    job = _Job(_holder(str(spec["holder"])), float(spec.get("pin_days") or 0) * 86400, str(spec.get("reason") or ""))
    _JOB = job

    def beat() -> None:
        while not job.stop.wait(HEARTBEAT_S):
            for root in list(job.used):
                cat = catalog_for(root)
                if not isinstance(cat, NullCatalog):
                    cat.renew_holder(job.holder)

    thread = threading.Thread(target=beat, name="cache-lease-heartbeat", daemon=True)
    thread.start()
    ok = False
    try:
        yield
        ok = True
    finally:
        job.stop.set()
        _JOB = None
        for root, keys in job.used.items():
            cat = catalog_for(root)
            if isinstance(cat, NullCatalog):
                continue
            if ok and job.pin_s > 0 and keys:
                cat.pin(sorted(keys), time.time() + job.pin_s, job.reason or holder_label(job.holder))
            cat.release_holder(job.holder)
            cat.flush()


def use(root: Path | str | None, key: str, kind: str = "session", purpose: str = "viewer",
        must_exist: bool = True, ttl: float | None = None) -> bool:
    """Reader entry point: lease `key` for the current job (when a job scope is active) or for `purpose`.
    False = miss. Never raises."""
    if root is None:
        return os.path.lexists(key) or not must_exist
    try:
        cat = catalog_for(root)
        job = _JOB
        if job is not None:
            got = cat.acquire(key, "job", job.holder, TTL["job"], must_exist)
            if got:
                job.used.setdefault(os.path.realpath(str(root)), set()).add(key)
            return got
        return cat.acquire(key, kind, _holder(purpose), ttl, must_exist)
    except Exception:
        return os.path.lexists(Path(root) / key) or not must_exist


def touch(root: Path | str | None, key: str) -> None:
    if root is None:
        return
    try:
        cat = catalog_for(root)
        job = _JOB
        if job is not None and not isinstance(cat, NullCatalog):
            if cat.acquire(key, "job", job.holder, TTL["job"], True):
                job.used.setdefault(os.path.realpath(str(root)), set()).add(key)
            return
        cat.touch(key)
    except Exception:
        pass


def miss(root: Path | str | None, key: str) -> None:
    try:
        if root is not None:
            catalog_for(root).miss(key)
    except Exception:
        pass


def note(root: Path | str | None, key: str, source: Path | str | None = None, rev: str | None = None) -> None:
    try:
        if root is not None:
            catalog_for(root).note(key, source, rev)
    except Exception:
        pass


def writes_allowed(root: Path | str | None, cls: str, need: int = 0) -> tuple[bool, str]:
    try:
        if root is None:
            return True, ""
        return catalog_for(root).writes_allowed(cls, need)
    except Exception:
        return True, ""


def release(root: Path | str | None, key: str, purpose: str) -> None:
    try:
        if root is not None:
            catalog_for(root).release(key, _holder(purpose))
    except Exception:
        pass


# ------------------------------------------------------------------------------------------------ policy (pure)
def _candidate(item: dict[str, Any], row: dict[str, Any] | None, leases: list[dict[str, Any]], now: float,
               revision: str | None) -> dict[str, Any]:
    row = row or {}
    last = max(row.get("last_access") or 0.0, item.get("mtime") or 0.0)
    if not row.get("last_access"):
        last = max(item.get("atime") or 0.0, item.get("mtime") or 0.0)
    orphan, why = False, ""
    source = row.get("source")
    if source:
        try:
            st = os.stat(source)
            if row.get("source_size") is not None and (st.st_size != row["source_size"]
                                                       or st.st_mtime_ns != row.get("source_mtime_ns")):
                orphan, why = True, "source file changed"
        except OSError:
            orphan, why = True, "source file deleted"
    if not orphan and revision and row.get("rev") and row["rev"] != revision:
        orphan, why = True, "decoder changed"
    return {"key": item["key"], "cls": item["cls"], "kind": item.get("kind", "entry"), "bytes": int(item["bytes"]),
            "files": item.get("files", 1), "paths": item["paths"], "mtime": item.get("mtime") or 0.0,
            "last_access": last, "idle_s": max(0.0, now - last), "orphan": orphan, "orphan_reason": why,
            "source": source, "source_name": os.path.basename(source) if source else "",
            "pinned": bool(row.get("pinned_until") and row["pinned_until"] > now),
            "pin_reason": row.get("pin_reason") or "", "hits": int(row.get("hits") or 0),
            "leases": [lease["label"] for lease in leases]}


def plan(items: list[dict[str, Any]], rows: dict[str, dict[str, Any]], leases: dict[str, list[dict[str, Any]]],
         settings: dict[str, Any], fs: dict[str, int], now: float, options: dict[str, Any] | None = None,
         revision: str | None = None, pressure: bool = False, classes: Iterable[str] = AUTO_CLASSES) -> dict[str, Any]:
    """What to remove now. Auto (options None): garbage, orphans, stale index/probe, per-class budgets (LRU), then
    the free-space watermarks and the total cap (score = idle s x bytes / rebuild weight). Manual (options): every
    entry of options["classes"] matching the filters. Leases and pins are always honoured (pins: unless
    include_pinned); idle grace protects recently used entries (shorter in emergency)."""
    managed = set(classes)
    r = resolve(settings, fs["total"])
    free = fs["free"]
    emergency = free < r["floor"]
    state = "emergency" if emergency else "high" if free < r["high_free"] else "normal"
    grace = dict(r["grace_s"])
    if emergency:
        grace = {cls: min(v, EMERGENCY_GRACE.get(cls, EMERGENCY_GRACE_OTHER)) for cls, v in grace.items()}
    cands = [_candidate(it, rows.get(it["key"]), leases.get(it["key"], []), now, revision) for it in items
             if it["cls"] in managed or it["cls"] in ("garbage", "legacy")]
    remove: list[dict[str, Any]] = []
    skipped: dict[str, dict[str, Any]] = {}
    chosen: set[str] = set()
    freed = 0

    def blocked(c: dict[str, Any], reason: str, include_pinned: bool = False, use_grace: bool = True) -> str:
        if c["leases"]:
            return "in use by " + ", ".join(sorted(set(c["leases"])))
        if c["pinned"] and not include_pinned:
            return f"pinned ({c['pin_reason'] or 'kept'})"
        if c["kind"] == "temp" and c["idle_s"] < TEMP_AGE_S:
            return "may still be written (younger than 1 h)"
        if use_grace and c["cls"] in grace and c["idle_s"] < grace[c["cls"]]:
            return f"used {_ago(c['idle_s'])} ago"
        return ""

    def take(c: dict[str, Any], reason: str, **kw: Any) -> bool:
        nonlocal freed
        if c["key"] in chosen:
            return False
        why = blocked(c, reason, **kw)
        if why:
            skipped.setdefault(c["key"], {**_brief(c), "reason": why})
            return False
        skipped.pop(c["key"], None)
        chosen.add(c["key"])
        remove.append({**_brief(c), "reason": reason})
        freed += c["bytes"]
        return True

    totals = {cls: 0 for cls in CLASSES}
    for c in cands:
        totals[c["cls"]] = totals.get(c["cls"], 0) + c["bytes"]
    target = 0
    if options is None:
        for c in sorted((c for c in cands if c["cls"] == "garbage"), key=lambda c: -c["bytes"]):
            take(c, "leftover" if c["kind"] != "trash" else "trash", use_grace=False)
        for c in sorted((c for c in cands if c["orphan"] and c["cls"] in managed), key=lambda c: -c["bytes"]):
            take(c, "orphan: " + c["orphan_reason"], use_grace=False)
        for c in cands:
            if c["cls"] in ("index", "probe") and c["idle_s"] > r["stale_s"]:
                take(c, f"unused for {_ago(c['idle_s'])}")
        for cls in AUTO_CLASSES:
            if cls not in managed:
                continue
            budget = r["budgets"].get(cls)
            if budget is None:
                continue
            size = sum(c["bytes"] for c in cands if c["cls"] == cls and c["key"] not in chosen)
            for c in sorted((c for c in cands if c["cls"] == cls and c["key"] not in chosen),
                            key=lambda c: c["last_access"]):
                if size <= budget:
                    break
                if take(c, "over the class limit"):
                    size -= c["bytes"]
        managed_total = sum(totals.get(cls, 0) for cls in managed) - sum(
            c["bytes"] for c in remove if c["cls"] in managed)
        need_free = max(0, r["low_free"] - (free + freed)) if (pressure or free < r["high_free"]) else 0
        need_cap = max(0, managed_total - r["max_total"])
        target = max(need_free, need_cap)
        if target > 0:
            reason = "emergency: disk almost full" if emergency else (
                "disk free space below the high watermark" if need_free else "cache over its total limit")
            got = 0
            pool = [c for c in cands if c["cls"] in managed and c["key"] not in chosen]
            for c in sorted(pool, key=lambda c: -(c["idle_s"] * c["bytes"] / WEIGHTS.get(c["cls"], 1))):
                if got >= target:
                    break
                if take(c, reason):
                    got += c["bytes"]
    else:
        wanted = set(options.get("classes") or [])
        older = float(options.get("older_than_days") or 0) * 86400
        orphans_only = bool(options.get("orphans_only"))
        include_pinned = bool(options.get("include_pinned"))
        for c in sorted(cands, key=lambda c: (CLASSES.index(c["cls"]), c["last_access"])):
            if c["cls"] not in wanted:
                continue
            if c["cls"] in ("garbage", "legacy"):
                take(c, "leftover" if c["cls"] == "garbage" else "old leftover (not used by this version)",
                     include_pinned=True, use_grace=False)
                continue
            if orphans_only and not c["orphan"]:
                continue
            if older and c["idle_s"] < older:
                continue
            take(c, "manual" + (": orphan, " + c["orphan_reason"] if c["orphan"] else ""),
                 include_pinned=include_pinned, use_grace=not c["orphan"])
    by_class: dict[str, dict[str, int]] = {}
    for c in remove:
        b = by_class.setdefault(c["cls"], {"entries": 0, "bytes": 0})
        b["entries"] += 1
        b["bytes"] += c["bytes"]
    return {"remove": remove, "skipped": list(skipped.values()), "bytes": freed, "by_class": by_class,
            "state": state, "fs": dict(fs), "resolved": r, "target": target,
            "free_after": free + freed}


def _brief(c: dict[str, Any]) -> dict[str, Any]:
    return {k: c[k] for k in ("key", "cls", "kind", "bytes", "files", "paths", "last_access", "idle_s", "orphan",
                              "source_name", "pinned", "mtime")}


# ------------------------------------------------------------------------------------------------ trash
def purge_trash(root: Path | str, rate_bytes: float = 200e6, rate_files: float = 500.0,
                stop: threading.Event | None = None, sleep: Callable[[float], None] = time.sleep,
                mounts: Iterable[str] = ()) -> dict[str, int]:
    """Delete .trash content (and <mount>/.trash) at <= rate_bytes/s and <= rate_files unlinks/s (I6)."""
    removed = {"files": 0, "bytes": 0}
    real = os.path.realpath(str(root))
    for base in [os.path.join(real, TRASH)] + [os.path.join(real, m, TRASH) for m in mounts]:
        got = _purge(base, rate_bytes, rate_files, stop, sleep)
        removed["files"] += got["files"]
        removed["bytes"] += got["bytes"]
    return removed


def _purge(base: str, rate_bytes: float, rate_files: float, stop: threading.Event | None,
           sleep: Callable[[float], None]) -> dict[str, int]:
    removed = {"files": 0, "bytes": 0}
    if not os.path.isdir(base) or os.path.islink(base):
        return removed
    dev = os.lstat(base).st_dev
    for dirpath, dirnames, filenames in os.walk(base, topdown=False, followlinks=False):
        for name in filenames:
            if stop is not None and stop.is_set():
                return removed
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
                if st.st_dev != dev:
                    continue
                os.unlink(path)
            except OSError:
                continue
            removed["files"] += 1
            removed["bytes"] += _allocated(st)
            sleep(max(1.0 / rate_files, _allocated(st) / rate_bytes))
        for name in dirnames:
            try:
                os.rmdir(os.path.join(dirpath, name))
            except OSError:
                pass
    return removed


# ------------------------------------------------------------------------------------------------ cleaner
def lower_thread_priority() -> None:
    """nice 19 and the idle I/O class for the calling thread (Linux: per-thread; elsewhere best effort)."""
    try:
        tid = threading.get_native_id()
        os.setpriority(os.PRIO_PROCESS, tid, 19)
    except (AttributeError, OSError):
        return
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        # ioprio_set(IOPRIO_WHO_PROCESS=1, tid, IOPRIO_CLASS_IDLE(3) << 13): syscall 251 on x86_64, 30 on aarch64
        number = {"x86_64": 251, "aarch64": 30}.get(os.uname().machine)
        if number:
            libc.syscall(number, 1, tid, 3 << 13)
    except (OSError, AttributeError, ImportError):
        pass


class Cleaner:
    """The auto cleaner and the manual plan/clean API of one owner. One loop per owner (leader() decides in
    the containers); every cycle: purge trash, walk (bounded), reconcile, plan, evict (unless dry-run/off)."""

    def __init__(self, catalog: Catalog, settings: Callable[[], dict[str, Any]], *,
                 classes: Iterable[str] = AUTO_CLASSES, emit: Callable[[str, str, str], None] | None = None,
                 hint: Callable[[], str] | None = None, leader: Callable[[], bool] | None = None,
                 log: Callable[..., None] | None = None, scan_deadline_s: float = 60.0,
                 scan_max_entries: int = 2_000_000, debounce_s: float = 30.0, actor: str = "cleaner",
                 rate_bytes: float = 200e6, rate_files: float = 500.0, tops: Iterable[str] | None = None,
                 exclude_tops: Iterable[str] = ()) -> None:
        self.catalog = catalog
        self.shared_plans = False                                      # plans in the catalog (several API replicas)
        self.tops = set(tops) if tops is not None else None          # only these top folders (per-pod frames cleaner)
        self.exclude_tops = set(exclude_tops)                          # never these (another cleaner owns them)
        self.mounts = tuple(catalog.mounts)
        self.settings = settings
        self.classes = tuple(classes)
        self.emit = emit or (lambda severity, code, message: None)
        self.hint = hint or (lambda: "")
        self.leader = leader or (lambda: True)
        self.log = log or _log
        self.scan_deadline_s, self.scan_max_entries = scan_deadline_s, scan_max_entries
        self.debounce_s, self.actor = debounce_s, actor
        self.rate_bytes, self.rate_files = rate_bytes, rate_files
        self.lock = threading.Lock()           # one cycle or manual clean at a time
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.thread: threading.Thread | None = None
        self.plans: dict[str, dict[str, Any]] = {}
        self.last_scan: dict[str, Any] | None = None
        self.last_scan_at = 0.0
        self.last_run: dict[str, Any] = {}
        self.next_at = 0.0
        self.state = "normal"
        self.pressure = False
        self.stuck = False
        self.evictions: dict[str, int] = {}
        self.evicted_bytes: dict[str, int] = {}
        catalog.listeners.append(self.signal)
        catalog.floor_bytes = lambda fs: resolve(self.settings(), fs["total"])["floor"]

    # ---------------------------------------------------------------- loop
    def start(self) -> None:
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, name="cache-cleaner", daemon=True)
            self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake.set()

    def signal(self, key: str = "") -> None:
        self.wake.set()

    def _loop(self) -> None:
        lower_thread_priority()
        try:
            purge_trash(self.catalog.root, self.rate_bytes, self.rate_files, self.stop_event, mounts=self.mounts)
        except OSError:
            pass
        self.next_at = time.time() + 5
        while not self.stop_event.is_set():
            wait = self.next_at - time.time()
            if wait > 0:
                if self.wake.wait(min(wait, 5.0)):
                    self.wake.clear()
                    self.next_at = min(self.next_at, time.time() + self.debounce_s)
                continue
            try:
                interval = resolve(self.settings(), 1)["interval_s"]
            except (ValueError, KeyError):
                interval = 600.0
            self.next_at = time.time() + interval
            if not self.leader():
                continue
            try:
                self.run_cycle("timer")
            except Exception as exc:  # the loop must survive anything
                self.log("cache.cleaner.error", error=str(exc)[:300])

    # ---------------------------------------------------------------- scanning and usage
    def refresh(self, max_age: float = 0.0) -> dict[str, Any]:
        if self.last_scan is not None and time.time() - self.last_scan_at < max_age:
            return self.last_scan
        mounts = tuple(set(self.catalog.mounts) | set(self.mounts))
        result = scan(self.catalog.root, self.scan_deadline_s, self.scan_max_entries, self.catalog.created_at,
                      mounts=mounts, only=self.tops)
        if self.tops is not None:
            result["items"] = [i for i in result["items"] if i["key"].split("/", 1)[0] in self.tops]
        if self.exclude_tops:
            result["items"] = [i for i in result["items"] if i["key"].split("/", 1)[0] not in self.exclude_tops]
        self.catalog.flush()
        local = self.catalog.local
        self.catalog.reconcile([i for i in result["items"] if i["cls"] not in local], result["complete"])
        for cls, sub in local.items():
            sub.reconcile([i for i in result["items"] if i["cls"] == cls], result["complete"])
        self.last_scan, self.last_scan_at = result, time.time()
        return result

    def _rows_leases(self) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        rows = self.catalog.rows()
        leases = self.catalog.leases()
        for sub in set(self.catalog.local.values()):
            rows.update(sub.rows())
            for k, v in sub.leases().items():
                leases.setdefault(k, []).extend(v)
        return rows, leases

    def _plan(self, options: dict[str, Any] | None, fresh: bool = True) -> dict[str, Any]:
        result = self.refresh(0 if fresh else 30)
        rows, leases = self._rows_leases()
        fs = fs_stats(self.catalog.fs_path or self.catalog.real)
        out = plan(result["items"], rows, leases, self.settings(), fs, time.time(), options,
                   self.catalog.revision(), self.pressure, self.classes)
        out["complete"] = result["complete"]
        return out

    def run_cycle(self, reason: str = "timer") -> dict[str, Any]:
        started = time.time()
        mode = merged_settings(self.settings())["mode"]
        # Trash is purged outside the lock (rate-limited, can take seconds): usage and manual cleans stay responsive.
        purge_trash(self.catalog.root, self.rate_bytes, self.rate_files, self.stop_event, mounts=self.mounts)
        with self.lock:
            p = self._plan(None)
            r = p["resolved"]
            self._state(p, r)
            done = skipped = 0
            freed = 0
            if mode == "on":
                for item in p["remove"]:
                    if self.stop_event.is_set():
                        break
                    grace = 0.0 if item["reason"].startswith(("orphan", "leftover", "trash")) else \
                        r["grace_s"].get(item["cls"], 0.0) if p["state"] != "emergency" else \
                        EMERGENCY_GRACE.get(item["cls"], EMERGENCY_GRACE_OTHER)
                    ok, why = self.catalog.evict(item, item["reason"], self.actor, grace=grace,
                                                 expect_access=item["last_access"])
                    if ok:
                        done += 1
                        freed += item["bytes"]
                        self._count(item, item["reason"])
                    else:
                        skipped += 1
            elif mode == "dry-run" and p["remove"]:
                self.catalog.event("dry-run", f"would remove {len(p['remove'])} entries", self.actor,
                                   size=p["bytes"], detail={"by_class": p["by_class"]})
        if done:
            purge_trash(self.catalog.root, self.rate_bytes, self.rate_files, self.stop_event, mounts=self.mounts)
        fs = fs_stats(self.catalog.fs_path or self.catalog.real)
        stuck = p["state"] == "emergency" and fs["free"] < r["floor"] and mode == "on"
        if stuck and not self.stuck:  # once per episode, not every cycle
            hint = self.hint()
            self.emit("warning", "CACHE_EMERGENCY_STUCK",
                      f"Cache cleaning could not free enough space: {fs['free'] / GiB:.1f} GiB free on the cache "
                      f"disk; entries in use or pinned are kept." + (f" {hint}" if hint else ""))
        self.stuck = stuck
        self.last_run = {"at": started, "duration_s": round(time.time() - started, 3), "reason": reason,
                         "mode": mode, "state": p["state"], "removed": done, "skipped": skipped + len(p["skipped"]),
                         "freed_bytes": freed, "planned_bytes": p["bytes"], "free_bytes": fs["free"]}
        if done or skipped:
            self.catalog.event("cycle", reason, self.actor, size=freed, detail=self.last_run)
        self.log("cache.cycle", **{k: v for k, v in self.last_run.items() if k != "at"})
        return self.last_run

    def _state(self, p: dict[str, Any], r: dict[str, Any]) -> None:
        free = p["fs"]["free"]
        if free < r["high_free"]:
            self.pressure = True
        elif free >= r["low_free"]:
            self.pressure = False
        state = p["state"]
        if state == "emergency" and self.state != "emergency":
            self.emit("warning", "CACHE_EMERGENCY",
                      f"Cache disk almost full ({free / GiB:.1f} GiB free, floor {r['floor'] / GiB:.1f} GiB): new cache "
                      f"files are refused and unused cache entries are removed")
            self.catalog.event("emergency.on", f"{free} bytes free", self.actor)
        elif self.state == "emergency" and state != "emergency" and free >= r["low_free"]:
            self.emit("info", "CACHE_EMERGENCY_CLEAR", f"Cache disk back to {free / GiB:.1f} GiB free")
            self.catalog.event("emergency.off", f"{free} bytes free", self.actor)
        elif self.state == "emergency" and state != "emergency":
            state = "emergency"  # hysteresis: stays until the low watermark
        self.state = state

    def _count(self, item: dict[str, Any], reason: str) -> None:
        key = f"{item['cls']}|{reason.split(':')[0]}"
        self.evictions[key] = self.evictions.get(key, 0) + 1
        self.evicted_bytes[item["cls"]] = self.evicted_bytes.get(item["cls"], 0) + item["bytes"]

    # ---------------------------------------------------------------- manual
    def make_plan(self, options: dict[str, Any]) -> dict[str, Any]:
        classes = options.get("classes")
        if not isinstance(classes, list) or not classes or not all(c in CLASSES and c != "results" for c in classes):
            raise ValueError("choose cache classes to clean: " + ", ".join(c for c in CLASSES if c != "results"))
        older = options.get("older_than_days") or 0
        if type(older) not in (int, float) or not 0 <= older <= 3650:
            raise ValueError("older than must be 0 to 3650 days")
        for flag in ("orphans_only", "include_pinned"):
            if type(options.get(flag, False)) is not bool:
                raise ValueError(f"{flag} must be true or false")
        clean = {"classes": [c for c in classes if c in self.classes or c in ("garbage", "legacy")],
                 "older_than_days": older, "orphans_only": bool(options.get("orphans_only")),
                 "include_pinned": bool(options.get("include_pinned"))}
        with self.lock:
            p = self._plan(clean)
        plan_id = uuid.uuid4().hex[:16]
        now = time.time()
        self.plans = {k: v for k, v in self.plans.items() if now - v["created"] < 900}
        stored = {**p, "id": plan_id, "created": now, "options": clean}
        self.plans[plan_id] = stored
        if self.shared_plans:  # containers: the clean may reach another replica of the owner
            self.catalog.put_meta(f"plan:{plan_id}", json.dumps(stored, default=str), ttl=900)
        return public_plan(stored)

    def execute(self, plan_id: str, actor: str = "admin") -> dict[str, Any]:
        stored = self.plans.pop(str(plan_id), None)
        if self.shared_plans:  # the catalog copy is authoritative: a plan another replica ran is gone there
            text = self.catalog.take_meta(f"plan:{plan_id}")
            stored = (stored or json.loads(text)) if text else None
        if stored is None:
            raise ValueError("this preview expired or was already used; preview again")
        removed, skipped, freed = [], [], 0
        include_pinned = stored["options"].get("include_pinned", False)
        with self.lock:
            grace = stored["resolved"]["grace_s"]
            for item in stored["remove"]:
                g = 0.0 if item["cls"] in ("garbage", "legacy") or item["orphan"] else grace.get(item["cls"], 0.0)
                ok, why = self.catalog.evict(item, "manual", actor, grace=g,
                                             include_pinned=include_pinned or item["cls"] in ("garbage", "legacy"),
                                             expect_access=item["last_access"])
                if ok:
                    removed.append(item["key"])
                    freed += item["bytes"]
                    self._count(item, "manual")
                else:
                    skipped.append({"key": item["key"], "cls": item["cls"], "reason": why})
            self.catalog.event("manual", f"removed {len(removed)}, skipped {len(skipped)}", actor, size=freed,
                               detail={"plan": plan_id, "options": stored["options"]})
        threading.Thread(target=purge_trash, args=(self.catalog.root, self.rate_bytes, self.rate_files,
                                                   self.stop_event), kwargs={"mounts": self.mounts}, daemon=True,
                         name="cache-trash").start()
        self.last_scan_at = 0.0
        self.log("cache.manual", actor=actor, removed=len(removed), skipped=len(skipped), freed_bytes=freed)
        return {"removed": len(removed), "freed_bytes": freed, "skipped": skipped[:500],
                "skipped_count": len(skipped)}

    # ---------------------------------------------------------------- reporting
    def usage(self, max_age: float = 30.0) -> dict[str, Any]:
        with self.lock:
            result = self.refresh(max_age)
            rows, leases = self._rows_leases()
        fs = fs_stats(self.catalog.fs_path or self.catalog.real)
        settings = merged_settings(self.settings())
        r = resolve(settings, fs["total"])
        now = time.time()
        try:
            stats = self.catalog.stats(7)
        except CatalogError:
            stats = {}
        revision = self.catalog.revision()
        classes: dict[str, dict[str, Any]] = {}
        for cls in CLASSES:
            classes[cls] = {"class": cls, "label": LABELS[cls], "bytes": 0, "entries": 0, "oldest_access": None,
                            "leased": 0, "pinned": 0, "orphans": 0, "budget": r["budgets"].get(cls),
                            "rebuild": REBUILD[cls], "auto": cls in self.classes or cls == "garbage",
                            "grace_s": r["grace_s"].get(cls), "managed": cls in self.classes or
                            cls in ("garbage", "legacy")}
        reclaimable = 0
        for item in result["items"]:
            c = _candidate(item, rows.get(item["key"]), leases.get(item["key"], []), now, revision)
            b = classes[item["cls"]]
            b["bytes"] += item["bytes"]
            b["entries"] += 1
            b["leased"] += bool(c["leases"])
            b["pinned"] += c["pinned"]
            b["orphans"] += c["orphan"]
            if b["oldest_access"] is None or c["last_access"] < b["oldest_access"]:
                b["oldest_access"] = c["last_access"]
            grace = r["grace_s"].get(item["cls"], 0) if not c["orphan"] else 0
            if item["cls"] not in ("results",) and not c["leases"] and not c["pinned"] and c["idle_s"] >= grace and \
                    (item["cls"] in self.classes or item["cls"] in ("garbage", "legacy")):
                reclaimable += item["bytes"]
        for cls, b in classes.items():
            s = stats.get(cls, {})
            b["hits_7d"], b["misses_7d"] = s.get("hits", 0), s.get("misses", 0)
            b["reuse_7d"] = round(b["hits_7d"] / b["entries"], 2) if b["entries"] else None
        managed = sum(classes[c]["bytes"] for c in CLASSES if c not in ("results",) and classes[c]["managed"])
        lease_kinds: dict[str, int] = {}
        for items in leases.values():
            for lease in items:
                lease_kinds[lease["kind"]] = lease_kinds.get(lease["kind"], 0) + 1
        try:
            events = self.catalog.events(50)
        except CatalogError:
            events = []
        return {
            "available": True, "root": str(self.catalog.root), "fs": fs, "state": self.state, "mode": settings["mode"],
            "settings": settings, "resolved": r, "classes": [classes[c] for c in CLASSES],
            "managed_bytes": managed, "reclaimable_bytes": reclaimable,
            "results_bytes": classes["results"]["bytes"], "unmanaged": result["unmanaged"],
            "unmanaged_bytes": sum(result["unmanaged"].values()), "refused": result["refused"],
            "scan": {"at": result["at"], "complete": result["complete"], "entries": result["entries"],
                     "duration_s": result["duration_s"]},
            "last_run": self.last_run, "next_at": self.next_at, "events": events, "leases": lease_kinds,
            "counters": {"hits": dict(self.catalog.counters["hits"]), "misses": dict(self.catalog.counters["misses"]),
                         "evictions": dict(self.evictions), "evicted_bytes": dict(self.evicted_bytes)},
            "catalog_errors": self.catalog.errors, "catalog_last_error": self.catalog.last_error,
        }

    def metrics(self) -> dict[str, Any]:
        """The /api/health `cache` block (and Prometheus in the services); never walks the cache itself."""
        if self.last_scan is None:
            fs = fs_stats(self.catalog.fs_path or self.catalog.real)
            return {"mode": merged_settings(self.settings())["mode"], "state": self.state, "free_bytes": fs["free"],
                    "pending": True}
        u = self.usage(max_age=float("inf"))
        return {"mode": u["mode"], "state": u["state"], "free_bytes": u["fs"]["free"],
                "managed_bytes": u["managed_bytes"], "reclaimable_bytes": u["reclaimable_bytes"],
                "results_bytes": u["results_bytes"],
                "bytes": {c["class"]: c["bytes"] for c in u["classes"]},
                "entries": {c["class"]: c["entries"] for c in u["classes"]},
                "leases": u["leases"], "counters": u["counters"],
                "last_run": u["last_run"].get("at"), "floor_bytes": u["resolved"]["floor"],
                "high_free_bytes": u["resolved"]["high_free"], "low_free_bytes": u["resolved"]["low_free"]}


# ------------------------------------------------------------------------------------------------ containers: owner API
class RemoteCatalog:
    """Leases through the owning service's API (`POST /v1/cache/leases`) for a reader that shares the owner's volume
    but not its database (pq-service reading signatures on media-batch's PVC). Fails open like Catalog."""

    created_at = 0.0
    local: dict[str, Any] = {}

    def __init__(self, root: Path | str, url: str, timeout: float = 5.0) -> None:
        self.root, self.url, self.timeout = Path(root), url.rstrip("/"), timeout
        self.listeners: list[Callable[[str], None]] = []
        self._leases: dict[tuple[str, str], float] = {}
        self.errors = 0

    def _post(self, body: dict[str, Any]) -> dict[str, Any] | None:
        import urllib.request
        req = urllib.request.Request(self.url + "/v1/cache/leases", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except Exception:
            self.errors += 1
            return None

    def acquire(self, key: str, kind: str = "read", holder: str | None = None, ttl: float | None = None,
                must_exist: bool = True) -> bool:
        holder = holder or _holder(kind)
        ttl = float(ttl or TTL.get(kind, 120.0))
        now = time.time()
        known = self._leases.get((key, holder))
        if known is not None and known - now > ttl / 2 and (not must_exist or os.path.lexists(self.root / key)):
            return True
        out = self._post({"op": "acquire", "key": key, "kind": kind, "holder": holder, "ttl": ttl,
                          "must_exist": must_exist})
        if out is None:
            return os.path.lexists(self.root / key) or not must_exist
        if out.get("leased"):
            self._leases[(key, holder)] = now + ttl
        return bool(out.get("leased"))

    def release(self, key: str, holder: str | None = None, kind: str = "read") -> None:
        holder = holder or _holder(kind)
        self._leases.pop((key, holder), None)
        self._post({"op": "release", "key": key, "holder": holder})

    def renew_holder(self, holder: str, ttl: float = TTL["job"]) -> int:
        out = self._post({"op": "renew", "holder": holder, "ttl": ttl})
        return int((out or {}).get("renewed") or 0)

    def release_holder(self, holder: str) -> None:
        for (key, h) in list(self._leases):
            if h == holder:
                self._leases.pop((key, h), None)
        self._post({"op": "release_holder", "holder": holder})

    def pin(self, keys: Iterable[str], until: float | None, reason: str) -> int:
        out = self._post({"op": "pin", "keys": list(keys), "until": until, "reason": reason})
        return int((out or {}).get("pinned") or 0)

    def note(self, key: str, source: Path | str | None = None, rev: str | None = None) -> None:
        self._post({"op": "note", "key": key, "source": str(source) if source is not None else None, "rev": rev})

    def touch(self, key: str) -> None:
        pass  # hits are recorded by the owner's own readers; a remote reader's use is covered by its lease

    def miss(self, key: str) -> None:
        pass

    def flush(self) -> None:
        pass

    def writes_allowed(self, cls: str, need: int = 0) -> tuple[bool, str]:
        try:
            fs = fs_stats(self.root)
        except OSError:
            return True, ""
        floor = resolve({}, fs["total"])["floor"]
        ok = fs["free"] - need >= floor
        return ok, "" if ok else f"not enough disk space on the cache volume ({fs['free'] / GiB:.1f} GiB free)"


def owner_api(cleaner: "Cleaner", method: str, path: str, body: Any, settings_store: Any = None,
              actor: str = "health-service") -> tuple[int, Any]:
    """The owner API v1 of one cache owner (containers): GET /v1/cache/usage, POST /v1/cache/plan, POST
    /v1/cache/clean {plan_id}, POST /v1/cache/pins {keys|source, pin, days}, POST /v1/cache/leases {op, ...},
    GET/PUT /v1/cache/settings. Returns (status, json)."""
    cat = cleaner.catalog
    try:
        if method == "GET" and path == "/v1/cache/usage":
            return 200, cleaner.usage()
        if method == "POST" and path == "/v1/cache/plan":
            return 200, cleaner.make_plan(body if isinstance(body, dict) else {})
        if method == "POST" and path == "/v1/cache/clean":
            if not isinstance(body, dict) or not isinstance(body.get("plan_id"), str):
                raise ValueError("preview first: plan_id is required")
            return 200, cleaner.execute(body["plan_id"], str(body.get("actor") or actor)[:80])
        if method == "GET" and path == "/v1/cache/settings":
            return 200, {"settings": merged_settings(cleaner.settings())}
        if method == "PUT" and path == "/v1/cache/settings":
            if settings_store is None:
                raise ValueError("settings are not editable on this owner")
            total = fs_stats(cat.real)["total"]
            clean = validate_settings(body, total)
            settings_store.save(clean)
            cleaner.signal()
            return 200, {"settings": clean, "resolved": resolve(clean, total)}
        if method == "POST" and path == "/v1/cache/pins":
            if not isinstance(body, dict) or type(body.get("pin")) is not bool:
                raise ValueError("pin must be true or false")
            keys = body.get("keys")
            if keys is None and isinstance(body.get("source"), str):
                keys = cat.keys_for_source(body["source"])
            if not isinstance(keys, list) or not all(isinstance(k, str) and classify(k) for k in keys):
                raise ValueError("keys must be cache entry keys")
            if body["pin"]:
                days = body.get("days")
                until = time.time() + float(days) * 86400 if days else None
                return 200, {"entries": cat.pin(keys, until, str(body.get("reason") or "kept")[:200]), "keys": keys}
            return 200, {"entries": cat.unpin(keys), "keys": keys}
        if method == "POST" and path == "/v1/cache/leases":
            if not isinstance(body, dict):
                raise ValueError("send an object")
            op, key, holder = body.get("op"), body.get("key"), body.get("holder")
            if op in ("acquire", "release", "note") and (not isinstance(key, str) or not classify(key)):
                raise ValueError("unknown cache key")
            if op in ("acquire", "release", "renew", "release_holder") and not isinstance(holder, str):
                raise ValueError("holder is required")
            if op == "acquire":
                ttl = float(body.get("ttl") or 120)
                return 200, {"leased": cat.acquire(key, str(body.get("kind") or "read"), holder, min(ttl, 3600),
                                                   bool(body.get("must_exist", True)))}
            if op == "release":
                cat.release(key, holder)
                return 200, {"released": True}
            if op == "renew":
                return 200, {"renewed": cat.renew_holder(holder, min(float(body.get("ttl") or 120), 3600))}
            if op == "release_holder":
                cat.release_holder(holder)
                return 200, {"released": True}
            if op == "note":
                cat.note(key, body.get("source"), body.get("rev"))
                return 200, {"noted": True}
            if op == "pin":
                keys = body.get("keys") or []
                return 200, {"pinned": cat.pin([k for k in keys if isinstance(k, str) and classify(k)],
                                               body.get("until"), str(body.get("reason") or "")[:200])}
            raise ValueError("op must be acquire, release, renew, release_holder, note or pin")
        return 404, {"error": "not found"}
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except CatalogError as exc:
        return 503, {"error": f"cache catalog unavailable: {exc}"}


class MetaSettings:
    """Owner settings kept in the catalog (`cache_meta` k='settings'): shared by every replica, re-read at most every
    `ttl` s, so a change applies without restart. `defaults` come from the environment (chart values)."""

    def __init__(self, catalog: Catalog, defaults: dict[str, Any] | None = None, ttl: float = 15.0) -> None:
        self.catalog, self.defaults, self.ttl = catalog, dict(defaults or {}), ttl
        self._cached: tuple[float, dict[str, Any]] | None = None

    def __call__(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._cached and now - self._cached[0] < self.ttl:
            return self._cached[1]
        data = dict(self.defaults)
        try:
            text = self.catalog.get_meta("settings")
            if text:
                stored = json.loads(text)
                for key, value in stored.items():
                    if key in ("budgets", "grace_s") and isinstance(value, dict):
                        data[key] = {**(data.get(key) or {}), **value}
                    else:
                        data[key] = value
        except (CatalogError, ValueError):
            pass
        self._cached = (now, data)
        return data

    def save(self, settings: dict[str, Any]) -> None:
        self.catalog.put_meta("settings", json.dumps(settings))
        self._cached = None


class PgLeader:
    """Leader election for the cleaner of one owner: a session advisory lock held on a dedicated connection."""

    def __init__(self, connect: Callable[[], Any], lock_id: int) -> None:
        self.connect, self.lock_id = connect, lock_id
        self.conn: Any = None

    def __call__(self) -> bool:
        try:
            if self.conn is not None and not getattr(self.conn, "closed", False):
                self.conn.execute("SELECT 1")
                return True
            conn = self.connect()
            conn.autocommit = True
            got = conn.execute("SELECT pg_try_advisory_lock(%s)", (self.lock_id,)).fetchone()[0]
            if got:
                self.conn = conn
                return True
            conn.close()
        except Exception:
            try:
                if self.conn is not None:
                    self.conn.close()
            except Exception:
                pass
            self.conn = None
        return False


class ContainerOwner:
    """One cache owner in the containers (docs/cycle24 3.8): catalog and leases in the owner's PostgreSQL schema,
    settings shared through the catalog, one leader-elected cleaner per owner (pg_try_advisory_lock), optionally a
    per-pod frames catalog/cleaner (media-inspector's emptyDir), the owner API v1. The environment is set so that
    worker subprocesses (streamscope.worker jobs, proxy builds) use the same catalog."""

    def __init__(self, root: Path | str, db_url: str, schema: str, classes: Iterable[str], *, pod: str = "",
                 local_frames: bool = False, frames_budget: int | None = None, defaults: dict[str, Any] | None = None,
                 emit: Callable[[str, str, str], None] | None = None, log: Callable[..., None] | None = None) -> None:
        self.root = Path(root)
        os.environ.update({"CACHECTL_BACKEND": "postgresql", "CACHECTL_DB_URL": db_url, "CACHECTL_DB_SCHEMA": schema})
        if local_frames:
            os.environ["CACHECTL_LOCAL_CLASSES"] = "frames"
        else:
            os.environ.pop("CACHECTL_LOCAL_CLASSES", None)
        self.catalog = catalog_for(self.root)
        if not isinstance(self.catalog, Catalog):
            raise CatalogError("cache catalog unavailable")
        self.settings = MetaSettings(self.catalog, defaults)
        lock_id = 7240500 + (sum(schema.encode()) % 1000)
        backend = self.catalog.backend
        self.leader = PgLeader(backend.connect, lock_id) if isinstance(backend, PgBackend) else (lambda: True)
        actor = f"cleaner@{pod or socket.gethostname()}"
        self.cleaner = Cleaner(self.catalog, self.settings, classes=[c for c in classes if c != "frames"],
                               exclude_tops=("frames",) if local_frames else (), leader=self.leader, emit=emit,
                               log=log, actor=actor)
        self.cleaner.shared_plans = True
        self.frames_cleaner: Cleaner | None = None
        if local_frames and "frames" in self.catalog.local:
            cap = frames_budget

            def frames_settings() -> dict[str, Any]:
                shared = merged_settings(self.settings())
                budget = parse_size(shared["budgets"]["frames"], 1)
                if cap is not None:
                    budget = min(budget, cap)
                return {**shared, "budgets": {**shared["budgets"], "frames": budget}, "max_total": budget}

            self.frames_cleaner = Cleaner(self.catalog.local["frames"], frames_settings, classes=("frames",),
                                          tops=("frames",), emit=emit, log=log, actor=f"frames@{pod or 'pod'}",
                                          debounce_s=10.0)

    def start(self) -> None:
        self.cleaner.start()
        if self.frames_cleaner:
            self.frames_cleaner.start()

    def stop(self) -> None:
        self.cleaner.stop()
        if self.frames_cleaner:
            self.frames_cleaner.stop()
        self.catalog.flush()

    def handle(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        status, out = owner_api(self.cleaner, method, path, body, self.settings)
        if status == 200 and method == "GET" and path == "/v1/cache/usage" and self.frames_cleaner:
            frames = self.frames_cleaner.usage()
            for row in out["classes"]:
                if row["class"] == "frames":
                    row.update({k: v for k, v in next(c for c in frames["classes"] if c["class"] == "frames").items()
                                if k != "class"})
                    row["per_pod"] = True
        return status, out


def public_plan(p: dict[str, Any], limit: int = 500) -> dict[str, Any]:
    keep = ("key", "cls", "bytes", "files", "last_access", "orphan", "source_name", "pinned", "reason", "kind")
    return {"id": p.get("id"), "created": p.get("created"), "options": p.get("options"), "state": p["state"],
            "bytes": p["bytes"], "by_class": p["by_class"], "free_bytes": p["fs"]["free"],
            "total_bytes": p["fs"]["total"], "free_after": p["free_after"], "complete": p.get("complete", True),
            "remove": [{k: c.get(k) for k in keep} for c in p["remove"][:limit]], "remove_count": len(p["remove"]),
            "skipped": [{k: c.get(k) for k in keep} for c in p["skipped"][:limit]], "skipped_count": len(p["skipped"]),
            "rebuild": {cls: REBUILD[cls] for cls in p["by_class"]}}


def _log(event: str, **fields: Any) -> None:
    print(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, default=str), flush=True)
