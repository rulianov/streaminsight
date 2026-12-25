"""Disk usage per StreamInsight data category (cycle 19). Standard library only; vendored byte for byte by health-service.

`scan()` walks each category root once with `os.scandir`: no symlink is followed, no mount point is crossed (`st_dev` of the root), a directory that
is the root of another category is left to that category (so "Other in data directory" never double counts captures, cache, ...), files listed by a
`kind: "files"` category (the database) are skipped by every walk, hard links are counted once. Sizes are allocated bytes (`st_blocks * 512`, what
`du` and `df` count) and apparent bytes (`st_size`). The walk is bounded by a deadline and an entry budget and returns what it has with
`complete: false`; permission errors are counted (`unreadable`), never fatal.

`report()` turns a scan into the `storage` block of `GET /api/health`: categories grouped by filesystem (each filesystem once), "not attributed"
bytes per filesystem (used - categories, clamped at 0), the share of the disk and the share of all StreamInsight data.

Run as a program it reads {"spec", "deadline_s", "max_entries"} as JSON on stdin, lowers its own priority and prints the scan as JSON:

    python -I diskusage.py < request.json
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from typing import Any, Callable, Iterable

TOP_CHILDREN = 8


def _real(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))


def _allocated(st: os.stat_result) -> int:
    blocks = getattr(st, "st_blocks", None)
    return int(blocks) * 512 if blocks is not None else int(st.st_size)


def _children(raw: dict[str, list[int]], labels: dict[str, str], top: int = TOP_CHILDREN) -> list[dict[str, Any]]:
    items = sorted(raw.items(), key=lambda kv: (-kv[1][0], kv[0]))
    out = [{"name": name, "label": labels.get(name, name), "bytes": v[0], "apparent_bytes": v[1], "files": v[2]} for name, v in items[:top]]
    rest = items[top:]
    if rest:
        out.append({"name": "", "label": f"Other ({len(rest)} items)", "other": True, "bytes": sum(v[0] for _, v in rest),
                    "apparent_bytes": sum(v[1] for _, v in rest), "files": sum(v[2] for _, v in rest)})
    return out


def stat_files(category: dict[str, Any], seen: set | None = None) -> dict[str, Any]:
    """A `kind: "files"` category: a plain `os.stat` of each listed file (missing files are skipped), no walk."""
    seen = set() if seen is None else seen
    labels = category.get("labels") or {}
    names = category.get("names") or {}
    total = apparent = count = unreadable = 0
    raw: dict[str, list[int]] = {}
    for path in category.get("files") or []:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            unreadable += 1
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_nlink > 1:
            if (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
        size, length = _allocated(st), int(st.st_size)
        total, apparent, count = total + size, apparent + length, count + 1
        name = names.get(path, os.path.basename(path))
        raw[name] = [size, length, 1]
    out = {"key": category["key"], "label": category.get("label", category["key"]), "path": category.get("path") or "", "kind": "files",
           "bytes": total, "apparent_bytes": apparent, "files": count, "complete": True, "unreadable": unreadable}
    if category.get("breakdown"):
        out["children"] = [{"name": n, "label": labels.get(n, n), "bytes": v[0], "apparent_bytes": v[1], "files": v[2]} for n, v in raw.items()]
    return out


def scan(spec: dict[str, Any], deadline_s: float = 60.0, max_entries: int = 2_000_000,
         clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """spec = {"categories": [{"key", "label", "path", "kind": "dir" | "files", "files": [...], "breakdown": bool, "labels": {child: label}}]}"""
    started, wall = clock(), time.time()
    categories = list(spec.get("categories") or [])
    roots: dict[str, str] = {}
    owned_files: set[str] = set()
    for c in categories:
        if c.get("kind") == "files":
            owned_files.update(_real(f) for f in c.get("files") or [])
        elif c.get("path"):
            roots.setdefault(_real(c["path"]), c["key"])
    seen: set[tuple[int, int]] = set()
    entries = 0
    out_of_budget = False
    results = []

    def over() -> bool:
        return entries >= max_entries or clock() - started > deadline_s

    for c in categories:
        if c.get("kind") == "files":
            results.append(stat_files(c, seen))
            continue
        res: dict[str, Any] = {"key": c["key"], "label": c.get("label", c["key"]), "path": c.get("path") or "", "kind": "dir", "bytes": 0,
                               "apparent_bytes": 0, "files": 0, "dirs": 0, "complete": True, "unreadable": 0}
        results.append(res)
        if not c.get("path"):
            res["missing"] = True
            continue
        root = _real(c["path"])
        if roots.get(root) != c["key"]:
            res["duplicate_of"] = roots.get(root)
            continue
        if out_of_budget:
            res["complete"] = False
            continue
        try:
            top_stat = os.lstat(root)
        except FileNotFoundError:
            res["missing"] = True
            continue
        except OSError as exc:
            res["unreadable"], res["error"] = 1, f"{type(exc).__name__}: {exc.strerror or exc}"
            continue
        raw: dict[str, list[int]] = {}

        def add(st: os.stat_result, name: str | None, is_dir: bool) -> None:
            size, length = _allocated(st), int(st.st_size)
            res["bytes"] += size
            res["apparent_bytes"] += length
            if is_dir:
                res["dirs"] += 1
            else:
                res["files"] += 1
            if name is not None:
                slot = raw.setdefault(name, [0, 0, 0])
                slot[0] += size
                slot[1] += length
                slot[2] += 0 if is_dir else 1

        if not stat.S_ISDIR(top_stat.st_mode):
            add(top_stat, None, False)
            continue
        dev = top_stat.st_dev
        add(top_stat, None, True)
        stack: list[tuple[str, str | None]] = [(root, None)]
        while stack:
            if over():
                out_of_budget = True
                break
            directory, top = stack.pop()
            try:
                iterator = os.scandir(directory)
            except OSError:
                res["unreadable"] += 1
                continue
            with iterator:
                for entry in iterator:
                    entries += 1
                    if entries % 1024 == 0 and over():
                        out_of_budget = True
                        break
                    path = entry.path
                    if path in owned_files or (path in roots and roots[path] != c["key"]):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        res["unreadable"] += 1
                        continue
                    name = top if top is not None else entry.name
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev != dev:
                            continue
                        add(st, name, True)
                        stack.append((path, name))
                        continue
                    if st.st_nlink > 1:
                        if (st.st_dev, st.st_ino) in seen:
                            continue
                        seen.add((st.st_dev, st.st_ino))
                    add(st, name, False)
            if out_of_budget:
                break
        if out_of_budget:
            res["complete"] = False
        if c.get("breakdown"):
            res["children"] = _children(raw, c.get("labels") or {})
    return {"scanned_at": wall, "duration_s": round(clock() - started, 3), "entries": entries,
            "complete": not out_of_budget and all(r.get("complete", True) for r in results), "categories": results}


# ------------------------------------------------------------------ filesystems and the API block
def existing(path: str) -> str:
    """The path itself or its nearest existing ancestor (a configured directory may not exist yet)."""
    target = os.path.abspath(str(path))
    while not os.path.exists(target) and os.path.dirname(target) != target:
        target = os.path.dirname(target)
    return target


def statfs(path: str) -> dict[str, Any]:
    """Filesystem totals the way `df` (and psutil.disk_usage) report them: free = available to unprivileged users, the root reserve apart."""
    v = os.statvfs(path)
    total = v.f_blocks * v.f_frsize
    free_all = v.f_bfree * v.f_frsize
    avail = v.f_bavail * v.f_frsize
    used = total - free_all
    return {"total_bytes": total, "used_bytes": used, "free_bytes": avail, "reserved_bytes": max(0, free_all - avail),
            "used_percent": round(100.0 * used / (used + avail), 1) if used + avail else 0.0}


def mount_point(path: str) -> str:
    """The highest ancestor on the same device (the mount point), without reading /proc."""
    path = os.path.realpath(existing(path))
    dev = os.stat(path).st_dev
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            return path
        try:
            if os.stat(parent).st_dev != dev:
                return path
        except OSError:
            return path
        path = parent


def _fs_info(path: str, partitions: Iterable[dict[str, Any]]) -> dict[str, Any]:
    target = existing(path)
    dev = os.stat(target).st_dev
    info: dict[str, Any] = {"dev": dev, **statfs(target)}
    best = None
    for part in partitions or ():
        mount = part.get("mount") or part.get("mountpoint")
        if not mount:
            continue
        try:
            if os.stat(mount).st_dev != dev:
                continue
        except OSError:
            continue
        if best is None or len(mount) > len(best.get("mount") or best.get("mountpoint")):
            best = part
    if best is not None:
        info["mount"] = best.get("mount") or best.get("mountpoint")
        info["fstype"] = best.get("fstype", "")
        if best.get("label"):  # cycle 31 C3: "container root" for the overlay /
            info["label"] = best["label"]
    else:
        info["mount"] = mount_point(target)
        info["fstype"] = ""
    return info


def _pct(part: float, whole: float) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def report(scan_result: dict[str, Any] | None, spec: dict[str, Any], state: str = "ok", error: str = "", interval_s: float = 300.0,
           next_at: float | None = None, partitions: Iterable[dict[str, Any]] = (), extra: Iterable[dict[str, Any]] = ()) -> dict[str, Any]:
    """The `storage` block. `kind: "files"` categories are stat'ed live (cheap), the walked ones come from the last scan. `extra` rows (sizes not
    on a mounted path, e.g. PostgreSQL) are listed without a filesystem. `extra:*` keys are attributed to their filesystem but are not
    StreamInsight data (no share of StreamInsight data)."""
    scanned = {c["key"]: c for c in (scan_result or {}).get("categories") or []}
    partitions = list(partitions or ())
    rows: list[dict[str, Any]] = []
    filesystems: dict[Any, dict[str, Any]] = {}
    for c in spec.get("categories") or []:
        live = c.get("kind") == "files"
        s = stat_files(c) if live else scanned.get(c["key"])
        if s is None or s.get("duplicate_of"):
            continue
        anchor = c.get("path") or next(iter(c.get("files") or []), "")
        fs_id = None
        if anchor:
            try:
                dev = os.stat(existing(anchor)).st_dev
                if dev not in filesystems:
                    info = _fs_info(anchor, partitions)
                    info["id"] = c.get("fs_id") or f"fs:{dev}"
                    if c.get("fs_label"):
                        info["label"] = c["fs_label"]
                    filesystems[dev] = info
                fs_id = filesystems[dev]["id"]
            except OSError:
                fs_id = None
        row = {"key": c["key"], "label": c.get("label", c["key"]), "path": c.get("display_path") or c.get("path") or anchor, "fs": fs_id,
               "bytes": int(s.get("bytes") or 0), "apparent_bytes": int(s.get("apparent_bytes") or 0), "files": int(s.get("files") or 0),
               "complete": bool(s.get("complete", True)), "unreadable": int(s.get("unreadable") or 0), "live": live}
        if s.get("missing"):
            row["missing"] = True
        if s.get("error"):
            row["error"] = s["error"]
        if "children" in s:
            row["children"] = s["children"]
        rows.append(row)
    for e in extra or ():
        rows.append({"fs": None, "files": 0, "apparent_bytes": int(e.get("bytes") or 0), "complete": True, "unreadable": 0, "live": True, **e})
    app_bytes = sum(r["bytes"] for r in rows if not str(r["key"]).startswith("extra:"))
    fs_out = []
    for info in filesystems.values():
        mine = [r for r in rows if r["fs"] == info["id"]]
        attributed = sum(r["bytes"] for r in mine)
        fs_out.append({"id": info["id"], "mount": info["mount"], "fstype": info["fstype"], **({"label": info["label"]} if "label" in info else {}),
                       "total_bytes": info["total_bytes"], "used_bytes": info["used_bytes"], "free_bytes": info["free_bytes"],
                       "reserved_bytes": info["reserved_bytes"], "used_percent": info["used_percent"], "attributed_bytes": attributed,
                       "other_bytes": max(0, info["used_bytes"] - attributed), "categories": [r["key"] for r in mine]})
    totals = {f["id"]: f["total_bytes"] for f in fs_out}
    for r in rows:
        r["share_fs_percent"] = _pct(r["bytes"], totals.get(r["fs"], 0)) if r["fs"] else None
        r["share_app_percent"] = None if str(r["key"]).startswith("extra:") else _pct(r["bytes"], app_bytes)
    has_scan = scan_result is not None
    return {"state": state, "error": error, "scanned_at": scan_result.get("scanned_at") if has_scan else None,
            "duration_s": scan_result.get("duration_s") if has_scan else None, "entries": scan_result.get("entries") if has_scan else None,
            "complete": bool(scan_result.get("complete")) if has_scan else False, "interval_s": interval_s, "next_at": next_at,
            "app_bytes": app_bytes, "filesystems": fs_out, "categories": rows}


def main() -> int:
    try:
        os.nice(19)
    except (AttributeError, OSError):
        pass
    request = json.load(sys.stdin)
    result = scan(request.get("spec") or {}, float(request.get("deadline_s", 60.0)), int(request.get("max_entries", 2_000_000)))
    json.dump(result, sys.stdout, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
