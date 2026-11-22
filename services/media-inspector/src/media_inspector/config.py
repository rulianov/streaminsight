"""Environment configuration (the same image serves the API, the proxy worker and the migrate Job)."""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MEDIA_ROOTS = ["/var/lib/streamscope/captures", "/var/lib/streamscope/uploads"]
DEFAULT_PQ_DIR = "/var/lib/streamscope/pq"     # cycle 21: resolve_media also serves <pq_dir>/references and /outputs (video files)
DEFAULT_PEERS_DNS = "media-inspector-peers.streaminsight-ingest.svc.cluster.local"


def _size(value: str) -> int:
    """Kubernetes quantity or plain bytes (3Gi, 512Mi, 3221225472)."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(Ki|Mi|Gi|Ti|K|M|G|T)?\s*", value or "")
    if not match:
        raise ValueError(f"invalid size {value!r}")
    unit = {"Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "Ti": 1 << 40, "K": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9,
            "T": 10 ** 12}.get(match.group(2) or "", 1)
    return int(float(match.group(1)) * unit)


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    media_roots: tuple[str, ...]
    cache_dir: str
    http_port: int
    affinity: bool
    peers_dns: str
    peers_refresh_s: float
    hop_connect_s: float
    hop_timeout_s: float
    relay_cache_bytes: int
    heartbeat_s: float
    stale_s: float
    reap_interval_s: float
    max_attempts: int
    drain_s: float
    pod_name: str
    pod_ip: str
    pq_dir: str = DEFAULT_PQ_DIR
    pq_url: str = ""              # pq-service: GET /v1/moved for links to files moved out of the PQ inbox ("" = off)
    # cycle 24: cache management (catalog + cleaners). The frames budget stays below the emptyDir sizeLimit.
    cache_managed: bool = True
    frames_size_limit: int = 3 << 30
    cache_defaults: dict | None = None    # MI_CACHE_SETTINGS (JSON): defaults until an admin saves settings

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("MI_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid MI_DB_SCHEMA {schema!r}")
        roots = json.loads(e.get("MI_MEDIA_ROOTS") or json.dumps(DEFAULT_MEDIA_ROOTS))
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
            raise ValueError("MI_MEDIA_ROOTS must be a JSON list of directory paths")
        return Config(
            db_url=e.get("MI_DB_URL", ""),
            db_schema=schema,
            media_roots=tuple(roots),
            cache_dir=e.get("MI_CACHE_DIR", "/var/lib/media-inspector/cache"),
            http_port=int(e.get("MI_HTTP_PORT", "8080")),
            affinity=_bool(e.get("MI_AFFINITY", "true")),
            peers_dns=e.get("MI_PEERS_DNS", DEFAULT_PEERS_DNS),
            peers_refresh_s=float(e.get("MI_PEERS_REFRESH_S", "5")),
            hop_connect_s=float(e.get("MI_HOP_CONNECT_S", "1")),
            hop_timeout_s=float(e.get("MI_HOP_TIMEOUT_S", "1900")),
            relay_cache_bytes=int(e.get("MI_RELAY_CACHE_BYTES", str(128 << 20))),
            heartbeat_s=float(e.get("MI_HEARTBEAT_S", "2")),
            stale_s=float(e.get("MI_STALE_S", "90")),
            reap_interval_s=float(e.get("MI_REAP_INTERVAL_S", "30")),
            max_attempts=int(e.get("MI_MAX_ATTEMPTS", "3")),
            drain_s=float(e.get("MI_DRAIN_S", "120")),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            pod_ip=e.get("POD_IP", ""),
            pq_dir=e.get("MI_PQ_DIR") or DEFAULT_PQ_DIR,
            pq_url=(e.get("MI_PQ_URL") or "").rstrip("/"),
            cache_managed=_bool(e.get("MI_CACHE_MANAGED", "true")),
            frames_size_limit=_size(e.get("MI_FRAMES_SIZE_LIMIT") or "3Gi"),
            cache_defaults=json.loads(e.get("MI_CACHE_SETTINGS") or "{}"),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("MI_DB_URL is not set")

    @property
    def cache_path(self) -> Path:
        return Path(self.cache_dir)
