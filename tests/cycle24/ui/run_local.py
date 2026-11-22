"""Runs the real monolith for the cycle 24 media-cache checks (stress test, UI shots).

    PYTHONPATH=src python3 tests/cycle24/ui/run_local.py WORKDIR [--port 18240] [--media DIR] [--media-dir DIR]
        [--cache-dir DIR] [--cache-json JSON]

* WORKDIR gets captures/, uploads/, cache/, pq/{references,outputs}; with --media DIR, DIR/*.ts are copied into
  pq/references (names starting with "ref") or pq/outputs (the others) once.
* --media-dir adds a media folder (files used in place), --cache-dir puts the cache elsewhere (a small test disk).
* --cache-json sets the `cache` settings (e.g. '{"budgets": {"proxy": "0"}, "interval_s": 60}').
* No stubs; nothing here touches a real StreamInsight, the cluster or any remote host.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> None:
    work = Path(sys.argv[1]).resolve()
    args = sys.argv[2:]

    def opt(name: str, default: str | None = None) -> str | None:
        return args[args.index(name) + 1] if name in args else default

    port = int(opt("--port", "18240"))
    for d in ("captures", "uploads", "pq/references", "pq/outputs", "pq/inbox"):
        (work / d).mkdir(parents=True, exist_ok=True)
    Path(opt("--cache-dir") or work / "cache").mkdir(parents=True, exist_ok=True)
    if opt("--media"):
        for src in sorted(Path(opt("--media")).glob("*.ts")):
            dest = work / ("pq/references" if src.name.startswith("ref") else "pq/outputs") / src.name
            if not dest.exists():
                shutil.copy2(src, dest)
    config = {"http_bind": "127.0.0.1", "http_port": port, "access_log": False,
              "database": str(work / "streamscope.db"), "capture_dir": str(work / "captures"),
              "upload_dir": str(work / "uploads"), "cache_dir": opt("--cache-dir") or str(work / "cache"),
              "media_dirs": [str(Path(opt("--media-dir")).resolve())] if opt("--media-dir") else [],
              "retention_days": 1, "streams": [], "storage_scan_interval_s": 60}
    if opt("--cache-json"):
        config["cache"] = json.loads(opt("--cache-json"))
    (work / "config.json").write_text(json.dumps(config, indent=2))
    meta = work / "pkgmeta" / "streamscope-0.17.0.dev0.dist-info"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "METADATA").write_text("Metadata-Version: 2.1\nName: streamscope\nVersion: 0.17.0.dev0\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parents[3] / "src"),
                                                         str(work / "pkgmeta")])}
    print(f"monolith http://127.0.0.1:{port}/  work {work}", flush=True)
    app = subprocess.Popen([sys.executable, "-m", "streamscope.app", "--config", str(work / "config.json")], env=env)
    try:
        app.wait()
    finally:
        app.terminate()


if __name__ == "__main__":
    main()
