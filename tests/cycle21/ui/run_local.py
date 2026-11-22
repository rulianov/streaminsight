"""Runs the real monolith for the cycle 21 W4 PQ viewer and the cycle 20 report/ingest integration checks.

    PYTHONPATH=src python3 tests/cycle21/ui/run_local.py WORKDIR [--media DIR] [--port 18210]

* No stubs: the report API (cycle 20 W6), file sources and inbox (W5/W9) and the frame API (cycle 21 W2) are the real
  monolith code. PQ comparisons run real ffmpeg/libvmaf jobs.
* With --media DIR, files are copied in once: DIR/*.mov -> pq/references, DIR/*.mp4 and *.ts -> pq/outputs
  (make them with tests/cycle20/ui/make_media.sh; tests/cycle21/ui/make_glitch.sh adds an encode with a dropped
  picture and a damaged second).

Nothing here touches a real StreamInsight, the cluster or any remote host."""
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
    port = int(args[args.index("--port") + 1]) if "--port" in args else 18210
    for d in ("captures", "uploads", "cache", "pq/references", "pq/outputs", "pq/inbox"):
        (work / d).mkdir(parents=True, exist_ok=True)
    if "--media" in args:
        media = Path(args[args.index("--media") + 1])
        for src in sorted(media.iterdir()):
            dest = {".mov": "pq/references", ".mp4": "pq/outputs", ".ts": "pq/outputs"}.get(src.suffix)
            if dest and not (work / dest / src.name).exists():
                shutil.copy2(src, work / dest / src.name)
    config = {"http_bind": "127.0.0.1", "http_port": port, "access_log": False,
              "database": str(work / "streamscope.db"), "capture_dir": str(work / "captures"),
              "upload_dir": str(work / "uploads"), "cache_dir": str(work / "cache"), "media_dirs": [],
              "retention_days": 1, "streams": []}
    (work / "config.json").write_text(json.dumps(config))
    meta = work / "pkgmeta" / "streamscope-0.0.0.dev0.dist-info"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "METADATA").write_text("Metadata-Version: 2.1\nName: streamscope\nVersion: 0.0.0.dev0\n")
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
