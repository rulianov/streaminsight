"""Environment configuration (the same image serves the API and the migrate Job). See docs/cycle5-media-catalog.md 2.2."""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_ANALYZE_URL = "http://traefik.kube-system.svc.cluster.local/api/analyze"


def _list(value: str | None, name: str) -> list[str]:
    items = json.loads(value or "[]")
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise ValueError(f"{name} must be a JSON list of strings")
    return items


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    mount: str
    capture_dir: str
    upload_dir: str
    media_dirs: tuple[str, ...]
    staging_dir: str
    max_upload_bytes: int
    legacy_url: str
    analyze_url: str
    inuse_urls: tuple[str, ...]
    import_interval_s: float
    upload_expiry_s: float
    lease_s: float
    upload_write_mbps: float
    drain_s: float
    janitor_interval_s: float
    http_port: int
    pod_name: str
    pod_ip: str

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("CAT_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid CAT_DB_SCHEMA {schema!r}")
        mount = e.get("CAT_MEDIA_MOUNT", "/var/lib/streamscope")
        return Config(
            db_url=e.get("CAT_DB_URL", ""),
            db_schema=schema,
            mount=mount,
            capture_dir=e.get("CAT_CAPTURE_DIR") or f"{mount}/captures",
            upload_dir=e.get("CAT_UPLOAD_DIR") or f"{mount}/uploads",
            media_dirs=tuple(_list(e.get("CAT_MEDIA_DIRS"), "CAT_MEDIA_DIRS")),
            staging_dir=e.get("CAT_STAGING_DIR") or f"{mount}/.staging",
            max_upload_bytes=int(e.get("CAT_MAX_UPLOAD_BYTES", str(50 << 30))),
            legacy_url=e.get("CAT_LEGACY_URL", DEFAULT_LEGACY_URL).rstrip("/"),
            analyze_url=e.get("CAT_ANALYZE_URL", DEFAULT_ANALYZE_URL),
            inuse_urls=tuple(u.rstrip("/") for u in _list(e.get("CAT_INUSE_URLS"), "CAT_INUSE_URLS")),
            import_interval_s=float(e.get("CAT_IMPORT_INTERVAL_S", "10")),
            upload_expiry_s=float(e.get("CAT_UPLOAD_EXPIRY_S", "86400")),
            lease_s=float(e.get("CAT_LEASE_S", "15")),
            upload_write_mbps=float(e.get("CAT_UPLOAD_WRITE_MBPS", "0")),
            drain_s=float(e.get("CAT_DRAIN_S", "280")),
            janitor_interval_s=float(e.get("CAT_JANITOR_INTERVAL_S", "60")),
            http_port=int(e.get("CAT_HTTP_PORT", "8080")),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            pod_ip=e.get("POD_IP", ""),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("CAT_DB_URL is not set")

    @property
    def staging_path(self) -> Path:
        return Path(self.staging_dir)
