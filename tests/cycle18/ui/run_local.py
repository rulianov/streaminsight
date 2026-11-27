"""Runs the real monolith on 127.0.0.1:18018 with an empty database and two disabled fake inputs, for the Admin page checks
(archive/cycles-0-25:docs/cycle18-implementation.md).

    PYTHONPATH=src python3 tests/cycle18/ui/run_local.py [workdir]

Open http://127.0.0.1:18018/#admin. Stop with Ctrl-C. The inputs are disabled (no receiver starts) and point at documentation
addresses; nothing here touches the lab server or a real stream."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

work = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="si18-"))
work.mkdir(parents=True, exist_ok=True)
streams = [
    {"id": "fake-udp", "name": "Fake multicast", "url": "udp://239.255.0.1:5000", "enabled": False, "expected_bitrate_bps": 0,
     "bitrate_tolerance_percent": 15.0, "capture_seconds": 60},
    {"id": "fake-srt", "name": "Fake SRT caller", "url": "srt://192.0.2.10:9000?mode=caller", "enabled": False, "expected_bitrate_bps": 0,
     "bitrate_tolerance_percent": 15.0, "capture_seconds": 60},
]
config = {
    "http_bind": "127.0.0.1", "http_port": 18018, "access_log": False,
    "database": str(work / "streamscope.db"), "capture_dir": str(work / "captures"), "upload_dir": str(work / "uploads"),
    "cache_dir": str(work / "cache"), "media_dirs": [], "retention_days": 30, "streams": streams,
}
(work / "config.json").write_text(json.dumps(config))
root = Path(__file__).resolve().parents[3]
print("monolith on http://127.0.0.1:18018/  work dir", work, flush=True)
app = subprocess.Popen([sys.executable, "-m", "streamscope.app", "--config", str(work / "config.json")],
                       env={**os.environ, "PYTHONPATH": str(root / "src")})
try:
    app.wait()
finally:
    app.terminate()
