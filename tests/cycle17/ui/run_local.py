"""Runs the real monolith on 127.0.0.1 with an empty database and a plain SMTP sink on 127.0.0.1:1025, for the UI checks (see README-ui.md).

    PYTHONPATH=src:tests python3 tests/cycle17/ui/run_local.py [workdir]

The monolith listens on http://127.0.0.1:18017/. Every message the sink receives is written to <workdir>/mail/NNN.eml (open it in a browser or mail
program to see the rendered email). Stop with Ctrl-C. Nothing here touches a real mail server or a real StreamInsight."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from cycle17.fakes import FakeSMTP

work = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="si17-"))
(work / "mail").mkdir(parents=True, exist_ok=True)
config = {
    "http_bind": "127.0.0.1", "http_port": 18017, "access_log": False,
    "database": str(work / "streamscope.db"), "capture_dir": str(work / "captures"), "upload_dir": str(work / "uploads"), "cache_dir": str(work / "cache"),
    "media_dirs": [], "retention_days": 1, "streams": [],
}
(work / "config.json").write_text(json.dumps(config))
sink = FakeSMTP(certs=None, offer_starttls=False, auth="", port=1025)
seen = 0
app = subprocess.Popen([sys.executable, "-m", "streamscope.app", "--config", str(work / "config.json")], env={**os.environ, "PYTHONPATH": "src"})
print("monolith on http://127.0.0.1:18017/  sink on 127.0.0.1:1025  work dir", work, flush=True)
try:
    while app.poll() is None:
        for message in sink.messages[seen:]:
            seen += 1
            (work / "mail" / f"{seen:03d}.eml").write_bytes(message["data"])
        time.sleep(0.5)
finally:
    app.terminate()
    sink.close()
