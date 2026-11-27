"""Runs the real monolith on 127.0.0.1:18022 with several days of synthetic history (tests/cycle22/synth.py) and an email
destination pointing at a local SMTP sink (127.0.0.1:1025, see smtp_sink.py), for the Reports checks
(archive/cycles-0-25:docs/cycle22-implementation.md).

    PYTHONPATH=src:tests python3 tests/cycle22/ui/run_local.py WORKDIR [--days 5]

Inputs are disabled (no receiver starts) and use documentation addresses; nothing touches the lab or a real stream."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cycle22 import synth  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("work")
ap.add_argument("--days", type=float, default=5)
ap.add_argument("--port", type=int, default=18022)
args = ap.parse_args()
work = Path(args.work)
work.mkdir(parents=True, exist_ok=True)
db = work / "streamscope.db"
if not db.exists():
    spec = synth.generate(db, (time.time() // 60) * 60 - args.days * 86400, args.days)
    print(f"generated {spec['rows']:,} rows", flush=True)
config = {
    "http_bind": "127.0.0.1", "http_port": args.port, "access_log": False, "timezone": "America/New_York",
    "database": str(db), "capture_dir": str(work / "captures"), "upload_dir": str(work / "uploads"),
    "cache_dir": str(work / "cache"), "media_dirs": [], "retention_days": 30, "streams": synth.config_streams(),
}
(work / "config.json").write_text(json.dumps(config))
notifications = work / "notifications.json"
if not notifications.exists():
    notifications.write_text(json.dumps({
        "enabled": False, "instance_name": "local-c22", "public_url": f"http://127.0.0.1:{args.port}",
        "channels": [{"id": "sink0001", "type": "email", "name": "Local sink", "enabled": True, "host": "127.0.0.1",
                      "port": 1025, "security": "none", "auth": "none", "from_addr": "streaminsight@example.com",
                      "to": ["noc@example.com"], "min_interval_s": 0}],
        "rules": []}))
root = Path(__file__).resolve().parents[3]
print(f"monolith on http://127.0.0.1:{args.port}/#reports  work dir {work}", flush=True)
app = subprocess.Popen([sys.executable, "-m", "streamscope.app", "--config", str(work / "config.json")],
                       env={**os.environ, "PYTHONPATH": str(root / "src"), "TZ": "America/New_York"})
try:
    app.wait()
finally:
    app.terminate()
