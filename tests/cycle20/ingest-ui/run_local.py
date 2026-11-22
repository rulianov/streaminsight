"""Runs the real monolith on 127.0.0.1:18027 (env PORT) for the Admin > Upload servers and File sources checks (cycle 20 W5/W9).

    PORT=18027 PYTHONPATH=src python3 tests/cycle20/ingest-ui/run_local.py [workdir] [--no-helper]

Everything lives in the work dir: a fake root-owned policy (as install.sh would write it, with 127.0.0.0/8 allowed so the
FTPS child can be tried from this machine), an empty status file (the helper is "installed" but never runs here, so
SFTP/SMB/NFS stay "applying" after a change), a mounted-folder stand-in `<work>/mnt/masters` with two small files and
`ingest_folder_prefixes = [<work>/mnt]`. Nothing touches the lab server, the cluster or a real stream. Ctrl-C stops it."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("--")]
work = Path(args[0] if args else tempfile.mkdtemp(prefix="si20-")).resolve()
work.mkdir(parents=True, exist_ok=True)
(work / "mnt" / "masters").mkdir(parents=True, exist_ok=True)
for name, size in (("master-uhd.mov", 3 << 20), ("ladder-2M.mp4", 1 << 20)):
    path = work / "mnt" / "masters" / name
    if not path.exists():
        path.write_bytes(os.urandom(size))
inbox = work / "pq" / "inbox"
policy = {"helper_version": "1.0", "inbox": str(inbox), "protocols": ["sftp", "ftp", "smb", "nfs"], "max_accounts": 8,
          "account_prefix": "siup-", "allowed_networks_max": ["192.0.2.0/24", "203.0.113.0/24", "127.0.0.0/8"],
          "manage_units": {"sftp": False, "smb": True, "nfs": True}, "firewall": "auto", "service_user": "streamscope",
          "uid": 996, "gid": 996}
settings = {}
if "--no-helper" not in sys.argv:
    (work / "policy.json").write_text(json.dumps(policy))
    (work / "status.json").write_text(json.dumps({"helper_version": "1.0", "generation": 0, "servers": {},
                                                  "host_key_fingerprints": ["ssh-ed25519 SHA256:exampleExampleExample"],
                                                  "firewall": {"state": "inactive", "message": "firewalld is not running"}}))
    (work / "helper").write_text("# stand-in\n")
settings = {"upload_servers_policy": str(work / "policy.json"), "upload_servers_status": str(work / "status.json"),
            "upload_servers_helper": str(work / "helper"), "upload_ftp_bind": "127.0.0.1"}
config = {
    "http_bind": "127.0.0.1", "http_port": int(os.environ.get("PORT", "18027")), "access_log": False,
    "database": str(work / "streamscope.db"), "capture_dir": str(work / "captures"), "upload_dir": str(work / "uploads"),
    "cache_dir": str(work / "cache"), "media_dirs": [], "retention_days": 30, "streams": [],
    "pq_dir": str(work / "pq"), "ingest_folder_prefixes": [str(work / "mnt")], **settings,
}
(work / "etc").mkdir(exist_ok=True)
(work / "etc" / "config.json").write_text(json.dumps(config))
root = Path(__file__).resolve().parents[3]
print(f"monolith on http://127.0.0.1:{config['http_port']}/#admin/uploads  work dir", work, flush=True)
app = subprocess.Popen([sys.executable, "-m", "streamscope.app", "--config", str(work / "etc" / "config.json")],
                       env={**os.environ, "PYTHONPATH": str(root / "src")})
try:
    app.wait()
finally:
    app.terminate()
