"""Environment configuration (the same image serves the API and the migrate Job). See docs/design/cycle5-media-catalog.md 2.2."""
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


def _quotas(value: str | None) -> dict[str, int]:
    """CAT_UPLOAD_QUOTAS: JSON object {tus target id: bytes} (the monolith's settings["upload_quota_bytes"])."""
    items = json.loads(value or "{}")
    if not isinstance(items, dict) or not all(isinstance(k, str) and isinstance(v, int) and v >= 0 for k, v in items.items()):
        raise ValueError("CAT_UPLOAD_QUOTAS must be a JSON object of byte counts")
    return {k: v for k, v in items.items() if v}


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
    # cycle 20 W1c (1.2.0): library roots under pq/, tus targets for PQ files, quotas
    pq_dir: str = ""
    max_pq_upload_bytes: int = 2 << 40
    upload_quotas: dict[str, int] | None = None
    checksums: bool = True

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
            pq_dir=e.get("CAT_PQ_DIR") or f"{mount}/pq",
            max_pq_upload_bytes=int(e.get("CAT_MAX_PQ_UPLOAD_BYTES", str(2 << 40))),
            upload_quotas=_quotas(e.get("CAT_UPLOAD_QUOTAS")),
            checksums=e.get("CAT_CHECKSUMS", "1") not in ("0", "false", "no"),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("CAT_DB_URL is not set")

    @property
    def staging_path(self) -> Path:
        return Path(self.staging_dir)
