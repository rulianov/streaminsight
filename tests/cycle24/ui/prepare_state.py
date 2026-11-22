"""Fill a local monolith (tests/cycle24/ui/run_local.py, cache on its own disk) with a realistic cache for the UI shots:
proxies, indexes, frames, a PQ comparison (pinned signatures), old leftovers from "before cache management" (legacy
alignment/*.npy, a stray empty *.tmp.mp4) and one result whose source files were deleted.

    PYTHONPATH=src python tests/cycle24/ui/prepare_state.py http://127.0.0.1:18242 MEDIA_DIR CACHE_DIR
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path


def call(base: str, method: str, path: str, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    with urllib.request.urlopen(req, timeout=600) as resp:
        data = resp.read()
    try:
        return json.loads(data)
    except ValueError:
        return data


def main() -> None:
    base, media, cache = sys.argv[1].rstrip("/"), Path(sys.argv[2]), Path(sys.argv[3])
    call(base, "PUT", "/api/cache/settings", {"mode": "on", "budgets": {"proxy": "600MiB"}, "interval_s": 600})
    files = {Path(f["path"]).name: f["path"] for f in call(base, "GET", "/api/pq/files")["files"]}
    for name in ("fill-0.ts", "fill-1.ts", "fill-4.ts"):
        proxy = call(base, "POST", "/api/media/proxy", {"path": str(media / name), "stream": 0, "width": 960})
        while proxy["status"] == "running":
            time.sleep(1)
            proxy = call(base, "GET", f"/api/media/proxy/{proxy['key']}")
    for n in range(0, 60, 2):
        call(base, "GET", "/api/media/frame?" + urllib.parse.urlencode({"path": str(media / "fill-0.ts"), "stream": 0,
                                                                         "n": n, "fmt": "jpg"}))
    call(base, "GET", "/api/media/index?" + urllib.parse.urlencode({"path": str(media / "fill-2.ts"), "stream": 0}))
    # a comparison (its signatures are pinned for 14 days) and one whose encode is then deleted
    gone = Path(files["out-2.ts"]).with_name("deleted-encode.ts")
    shutil.copy2(files["out-2.ts"], gone)
    jobs = call(base, "POST", "/api/pq/jobs", {"reference": {"path": files["ref-720p.ts"]},
                                               "outputs": [{"path": files["out-1.ts"]}], "batch_name": "UI shots"})
    doomed = call(base, "POST", "/api/pq/jobs", {"reference": {"path": files["ref-720p.ts"]},
                                                 "outputs": [{"path": str(gone)}], "batch_name": "UI shots"})
    for job_id in (jobs[0]["id"], doomed[0]["id"]):
        while call(base, "GET", f"/api/pq/jobs/{job_id}")["status"] not in ("complete", "failed"):
            time.sleep(1)
    gone.unlink()
    # leftovers from before cache management (dated before the catalog was created)
    old = time.time() - 30 * 86400
    (cache / "alignment").mkdir(exist_ok=True)
    for i in range(3):
        path = cache / "alignment" / f"{i:040x}.npy"
        path.write_bytes(os.urandom(2_000_000))
        os.utime(path, (old, old))
    stray = cache / "proxy" / ("9" * 40 + ".tmp.mp4")
    stray.write_bytes(b"")
    os.utime(stray, (old, old))
    print(json.dumps(call(base, "GET", "/api/cache")["classes"], indent=1)[:2000])


if __name__ == "__main__":
    main()
