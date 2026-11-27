"""media-ingest configuration from the environment (chart: deploy/media-ingest, design docs/design/cycle20-pq-library-ingest-reports.md 6.7 and 6A.7)."""
from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, field
from typing import Any

DEFAULT_DENY = ["10.42.0.0/16", "10.43.0.0/16"]     # k3s pod and Service CIDRs (SSRF guard, MEDIA_INGEST_DENY_CIDRS)


def _json(name: str, default: Any) -> Any:
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        return json.loads(raw)
    except ValueError:
        raise SystemExit(f"{name} must be JSON") from None


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None or raw == "" else raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    db_url: str = ""
    db_schema: str = "ingest"
    http_port: int = 8080
    media_root: str = "/var/lib/streamscope"
    pq_dir: str = "/var/lib/streamscope/pq"
    staging: str = "/var/lib/streamscope/.staging"
    cache_dir: str = "/tmp/media-ingest"
    catalog_url: str = ""
    pq_url: str = ""               # cycle 21 inbox fix: pq-service base URL for the relocate hook ("" = move without it)
    moved_file: str = ""           # InboxWatcher's old -> new map ("" = <staging>/inbox-moved.json)
    namespace: str = "streaminsight-ingest"
    sources_secret: str = "si-ingest-sources"
    accounts_secret: str = "si-upload-accounts"
    enabled: bool = True
    allowed_networks: list[str] = field(default_factory=lambda: ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                                 "fc00::/7"])
    deny_cidrs: list[str] = field(default_factory=lambda: list(DEFAULT_DENY))
    folder_prefixes: list[str] = field(default_factory=lambda: ["/var/lib/streamscope/remote"])
    max_parallel: int = 2
    lease_s: float = 90.0
    worker_id: str = field(default_factory=socket.gethostname)
    # Upload servers (6A.7): {"sftp": {"deployment": "...", "service": "...", "port": 2222}, "ftp": {...}, "smb": {...}}
    upload_servers: dict[str, Any] = field(default_factory=dict)
    upload_networks_max: list[str] = field(default_factory=lambda: ["10.0.0.0/8", "172.16.0.0/12",
                                                                    "192.168.0.0/16"])
    nfs_external_path: str = ""
    public_host: str = ""
    ftp_received_token: str = ""
    watcher: bool = True

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(
            db_url=e("MI_DB_URL", ""), db_schema=e("MI_DB_SCHEMA", "ingest"), http_port=int(e("MI_HTTP_PORT", "8080")),
            media_root=e("MI_MEDIA_ROOT", "/var/lib/streamscope"), pq_dir=e("MI_PQ_DIR", "/var/lib/streamscope/pq"),
            staging=e("MI_STAGING", "/var/lib/streamscope/.staging"), cache_dir=e("MI_CACHE_DIR", "/tmp/media-ingest"),
            catalog_url=e("MI_CATALOG_URL", "").rstrip("/"), pq_url=e("MI_PQ_URL", "").rstrip("/"),
            moved_file=e("MI_MOVED_FILE", ""), namespace=e("MI_NAMESPACE", "streaminsight-ingest"),
            sources_secret=e("MI_SOURCES_SECRET", "si-ingest-sources"),
            accounts_secret=e("MI_ACCOUNTS_SECRET", "si-upload-accounts"), enabled=_bool("MI_ENABLED", True),
            allowed_networks=_json("MI_ALLOWED_NETWORKS", cls().allowed_networks),
            deny_cidrs=_json("MEDIA_INGEST_DENY_CIDRS", list(DEFAULT_DENY)),
            folder_prefixes=_json("MI_FOLDER_PREFIXES", ["/var/lib/streamscope/remote"]),
            max_parallel=int(e("MI_MAX_PARALLEL", "2")), lease_s=float(e("MI_LEASE_S", "90")),
            worker_id=e("MI_WORKER_ID", "") or socket.gethostname(),
            upload_servers=_json("MI_UPLOAD_SERVERS", {}),
            upload_networks_max=_json("MI_UPLOAD_NETWORKS_MAX", cls().upload_networks_max),
            nfs_external_path=e("MI_NFS_EXTERNAL_PATH", ""), public_host=e("MI_PUBLIC_HOST", ""),
            ftp_received_token=e("MI_FTP_TOKEN", ""), watcher=_bool("MI_WATCHER", True))

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("MI_DB_URL is required")

    def settings(self) -> dict[str, Any]:
        """The streamscope.ingest settings dict for this runtime."""
        return {"ingest_enabled": self.enabled, "ingest_allowed_networks": self.allowed_networks,
                "ingest_deny_networks": self.deny_cidrs, "ingest_folder_prefixes": self.folder_prefixes,
                "ingest_max_parallel": self.max_parallel}
