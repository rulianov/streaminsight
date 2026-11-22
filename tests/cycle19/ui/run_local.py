"""Runs the real monolith on 127.0.0.1:18019 with a synthetic data directory for the cycle 19 Health page shots (tests/cycle19/ui/shots).

    PYTHONPATH=src:tests python3 tests/cycle19/ui/run_local.py WORKDIR [--fill] [--max-entries N]

WORKDIR holds config.json, the database and the data folders (point it at a small dedicated filesystem, e.g. a disk image, to get a readable
"Disk usage" bar). --fill writes real files (captures, uploads, cache/proxy, cache/frames, pq/references, an old deployment backup) so the scan has
something to size; --max-entries cuts the scan (the "≥ lower bound" state). Three UDP inputs on 127.0.0.1 are configured (no traffic is needed).

WORKDIR/overlay.json ({"<input id>": {"telemetry_drops": 16}}) is merged into each receiver's state on every read, so the lifetime counter can be
moved while the page is open: a value present at the first health sample is a baseline ("lost earlier"), a later increase is a recent loss.
Nothing here touches a real StreamInsight."""
import json
import os
import sys
from pathlib import Path

MB = 1 << 20
PLAN = {"captures/2026-11-21/sports1-1.ts": 220, "captures/2026-11-21/hbo-1.ts": 160, "uploads/master.ts": 260, "cache/proxy/a.mp4": 420,
        "cache/proxy/b.mp4": 180, "cache/frames/f.bin": 90, "cache/index/i.bin": 6, "pq/references/ref.yuv": 120, "pq/outputs/out.mp4": 30,
        "deployment-backup-20261020/runtime.tar": 70, "notifications.json": 0}


def fill(root: Path) -> None:
    chunk = os.urandom(MB)
    for rel, size in PLAN.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= size * MB:
            continue
        with open(path, "wb") as f:
            for _ in range(size):
                f.write(chunk)
            if not size:
                f.write(b"{}")


def main() -> None:
    work = Path(sys.argv[1]).resolve()
    work.mkdir(parents=True, exist_ok=True)
    if "--fill" in sys.argv:
        fill(work)
    max_entries = int(sys.argv[sys.argv.index("--max-entries") + 1]) if "--max-entries" in sys.argv else 2_000_000
    config = {
        "http_bind": "127.0.0.1", "http_port": 18019, "access_log": False, "database": str(work / "streamscope.db"),
        "capture_dir": str(work / "captures"), "upload_dir": str(work / "uploads"), "cache_dir": str(work / "cache"), "media_dirs": [],
        "retention_days": 1, "storage_scan_interval_s": 60, "storage_scan_max_entries": max_entries,
        "streams": [{"id": name, "name": name, "url": f"udp://127.0.0.1:{port}", "enabled": True}
                    for name, port in (("SPORTS1-VVC", 15091), ("hallmark", 15092), ("euronews", 15093))],
    }
    (work / "config.json").write_text(json.dumps(config, indent=2))
    overlay_file = work / "overlay.json"
    if not overlay_file.exists():
        overlay_file.write_text("{}")

    from streamscope import app, receiver

    original = receiver.ProcessWorker.state

    def state(self):
        result = original(self)
        try:
            result.update(json.loads(overlay_file.read_text()).get(self.config.id, {}))
        except (OSError, ValueError):
            pass
        return result
    receiver.ProcessWorker.state = state
    sys.argv = ["streamscope", "--config", str(work / "config.json")]
    print("monolith on http://127.0.0.1:18019/#health  work dir", work, flush=True)
    app.main()


if __name__ == "__main__":
    main()
