"""`python -m media_ingest api | migrate | ftp`

api      HTTP API + transfer workers + (leader only) the inbox watcher
migrate  database schema (pre-install/pre-upgrade hook)
ftp      the FTPS upload server pod: streamscope.ftpserver as a child (media_ingest.ftpchild), completions posted to the API"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .log import log, set_role

USAGE = "usage: python -m media_ingest api | migrate | ftp"


@dataclass
class RootRef:
    id: str
    label: str
    path: Path


class Roots:
    """The two pick-up targets of the inbox watcher (LibraryRoots.get subset)."""

    def __init__(self, pq_dir: Path) -> None:
        self.items = {"pq-references": RootRef("pq-references", "PQ references", pq_dir / "references"),
                      "pq-outputs": RootRef("pq-outputs", "PQ outputs", pq_dir / "outputs")}

    def get(self, root_id: str) -> RootRef:
        return self.items[root_id]


def targets(cfg: Config) -> dict[str, Any]:
    from streamscope.monitor import MonitorManager
    from streamscope.pq_jobs import VIDEO_EXTENSIONS
    from streamscope.uploads import Target
    pq = Path(cfg.pq_dir)
    return {"pq-references": Target("pq-references", "PQ references", pq / "references", VIDEO_EXTENSIONS, False, 0),
            "pq-outputs": Target("pq-outputs", "PQ outputs", pq / "outputs", VIDEO_EXTENSIONS, False, 0),
            "pq-inbox": Target("pq-inbox", "PQ inbox", pq / "inbox", VIDEO_EXTENSIONS, False, 0),
            "uploads": Target("uploads", "Uploads", Path(cfg.media_root) / "captures" / "uploads",
                              MonitorManager.MEDIA_EXTENSIONS, False, 0)}


def run_api(cfg: Config, store: Any) -> int:
    from streamscope.inbox import InboxWatcher
    from streamscope.uploads import Checksums

    from .api import App, serve
    from .kube import KubeApi, SecretMap
    from .manager import CatalogStore, PgIngestManager
    from .servers import ClusterUploadServers
    kube = KubeApi()
    catalog = CatalogStore(cfg.catalog_url)
    checksums = Checksums(catalog)
    checksums.start()
    Path(cfg.staging).mkdir(parents=True, exist_ok=True)
    ingest = PgIngestManager(cfg, store, SecretMap(kube, cfg.namespace, cfg.sources_secret), targets(cfg), catalog,
                             checksums)
    servers = ClusterUploadServers(cfg, store, kube, SecretMap(kube, cfg.namespace, cfg.accounts_secret))
    from .relocate import PqRelocator
    pq = Path(cfg.pq_dir)
    relocator = PqRelocator(cfg.pq_url)        # cycle 21 inbox fix: pq-service checks and rewrites its jobs
    relocator.start()
    inbox = InboxWatcher(pq / "inbox", Roots(pq), catalog, checksums,
                         settings=lambda: servers.desired["inbox_settings"], on_closed=servers.set_closed,
                         account_for=servers.account_for, relocate=relocator,
                         moved_file=Path(cfg.moved_file or Path(cfg.staging) / "inbox-moved.json"))

    def leader() -> None:            # one watcher in the Deployment: PostgreSQL advisory lock
        while True:
            held = store.try_lock("media-ingest-inbox-watcher")
            if held is not None:
                log("inbox.leader")
                inbox.start()
                return
            time.sleep(15)

    if cfg.watcher:
        threading.Thread(target=leader, name="inbox-leader", daemon=True).start()
    return serve(App(cfg, store, ingest, servers, inbox))


# ---------------------------------------------------------------------------------------------- FTP pod
def ftp_config(cfg: Config, accounts_dir: Path, inbox: Path, workdir: Path) -> dict[str, Any]:
    """The streamscope.ftpserver config from the mounted Secret (`<name>.scrypt`, `<name>.meta`, `_ftp.json`) + env."""
    accounts = []
    for scrypt_file in sorted(accounts_dir.glob("*.scrypt")):
        name = scrypt_file.name[: -len(".scrypt")]
        meta = (accounts_dir / f"{name}.meta").read_text().split(";") if (accounts_dir / f"{name}.meta").exists() \
            else ["ftp", "0", ""]
        if "ftp" in meta[0].split(",") and meta[1] != "1":
            accounts.append({"name": name, "scrypt": scrypt_file.read_text().strip(), "subfolder": meta[2]})
    options = {}
    if (accounts_dir / "_ftp.json").exists():
        options = json.loads((accounts_dir / "_ftp.json").read_text())
    start, end = (int(p) for p in os.environ.get("MI_FTP_PASSIVE", "30000-30019").split("-"))
    return {"inbox": str(inbox), "port": int(os.environ.get("MI_FTP_PORT", "2121")), "bind": "0.0.0.0",
            "passive_ports": [start, end], "masquerade_address": os.environ.get("MI_FTP_MASQUERADE", ""),
            "plain_allowed": bool(options.get("plain_allowed")),
            "allowed_networks": options.get("allowed_networks") or cfg.upload_networks_max,
            "certfile": str(workdir / "cert.pem"), "keyfile": str(workdir / "key.pem"),
            "closed_flag": str(inbox / ".closed"), "accounts": accounts}


def start_ftp_child(config_file: Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "media_ingest.ftpchild", "--config", str(config_file)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)


def stop_ftp_child(child: subprocess.Popen, timeout: float = 10.0) -> bool:
    """Ask the child to exit by closing its stdin; never a signal (AppArmor may refuse it, see ftpchild)."""
    try:
        child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def run_ftp(cfg: Config) -> int:
    from streamscope.upload_servers import UploadServers
    accounts_dir = Path(os.environ.get("MI_ACCOUNTS_DIR", "/etc/si-accounts"))
    inbox = Path(os.environ.get("MI_FTP_INBOX", "/srv/upload/inbox"))
    workdir = Path(cfg.cache_dir)
    workdir.mkdir(parents=True, exist_ok=True)
    cert = UploadServers.__new__(UploadServers)      # only its certificate helper is used
    cert.cert_file, cert.key_file, cert.hostname = workdir / "cert.pem", workdir / "key.pem", cfg.public_host or "ftp"
    cert.ensure_certificate()
    api = os.environ.get("MI_API_URL", "http://media-ingest").rstrip("/")

    def digest() -> str:
        h = hashlib.sha256()
        for path in sorted(accounts_dir.glob("*")):
            if path.is_file():
                h.update(path.name.encode() + path.read_bytes())
        return h.hexdigest()

    stop = threading.Event()         # PID 1 ignores SIGTERM unless it has a handler
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: stop.set())

    while True:
        conf = ftp_config(cfg, accounts_dir, inbox, workdir)
        (workdir / "ftp.json").write_text(json.dumps(conf))
        seen = digest()
        child = start_ftp_child(workdir / "ftp.json")

        def forward(proc: subprocess.Popen) -> None:
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("event") != "received":
                    log("ftp." + str(event.get("event")), message=event.get("message"))
                    continue
                try:
                    relative = str(Path(event["path"]).resolve().relative_to(inbox.resolve()))
                except ValueError:
                    continue
                body = json.dumps({"relative": relative, "account": event.get("account"),
                                   "client": event.get("client")}).encode()
                request = urllib.request.Request(api + "/internal/inbox/received", data=body, method="POST",
                                                 headers={"Content-Type": "application/json",
                                                          "X-SI-Token": cfg.ftp_received_token})
                try:
                    urllib.request.urlopen(request, timeout=10).close()
                except OSError as exc:
                    log("ftp.notify_failed", level="warning", error=type(exc).__name__)   # the watcher's quiet period still applies

        threading.Thread(target=forward, args=(child,), daemon=True).start()
        while child.poll() is None:
            if stop.wait(10):
                stop_ftp_child(child)
                return 0
            if digest() != seen:                # accounts or options changed (kubelet Secret sync): restart
                log("ftp.reload")
                if not stop_ftp_child(child):   # leaving PID 1 ends every process; the kubelet starts a clean pod
                    log("ftp.reload_stuck", level="error")
                    return 1
                break
        else:
            log("ftp.exited", level="error", code=child.returncode)
            if stop.wait(5):
                return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ("api", "migrate", "ftp") or args:
        print(USAGE, file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    if role == "ftp":
        return run_ftp(cfg)
    cfg.require_db()
    from .store import PgStore
    store = PgStore(cfg.db_url, cfg.db_schema)
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(), schema=cfg.db_schema)
        return 0
    return run_api(cfg, store)


if __name__ == "__main__":
    sys.exit(main())
