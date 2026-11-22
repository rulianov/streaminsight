"""Environment configuration (one image serves the API, the worker and the migrate Job)."""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass

DEFAULT_MEDIA_ROOTS = ["/var/lib/streamscope/captures", "/var/lib/streamscope/uploads"]
# Since monolith 0.16 resolve_media also accepts video files in <pq_dir>/references, /outputs and /inbox (settings["pq_dir"],
# else <dirname(settings["database"])>/pq, i.e. /var/lib/streamscope/pq on the legacy layout).
DEFAULT_PQ_DIR = "/var/lib/streamscope/pq"
DEFAULT_CACHE_DIR = "/var/lib/streamscope/cache"     # legacy cache_dir: files under it are never media
DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_FILES_URL = "http://traefik.kube-system.svc.cluster.local/api/files"
DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
ID_BASE = 1_000_000


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("ts-analysis")
    except Exception:
        return "0"


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    media_roots: tuple[str, ...]
    id_base: int
    legacy_url: str
    db_owners: tuple[dict[str, str], ...]
    files_url: str
    nats_url: str
    http_port: int
    heartbeat_s: float
    stale_s: float
    reap_interval_s: float
    max_attempts: int
    retention_days: int
    version: str
    pod_name: str
    pq_dir: str = DEFAULT_PQ_DIR
    cache_dir: str = DEFAULT_CACHE_DIR

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("TA_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid TA_DB_SCHEMA {schema!r}")
        roots = json.loads(e.get("TA_MEDIA_ROOTS") or json.dumps(DEFAULT_MEDIA_ROOTS))
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
            raise ValueError("TA_MEDIA_ROOTS must be a JSON list of directory paths")
        owners = json.loads(e.get("TA_DB_OWNERS") or "[]")
        if not isinstance(owners, list) or not all(
                isinstance(o, dict) and all(isinstance(o.get(k), str) and o[k] for k in ("name", "url", "table")) for o in owners):
            raise ValueError('TA_DB_OWNERS must be a JSON list of {"name","url","table"} objects')
        return Config(
            db_url=e.get("TA_DB_URL", ""),
            db_schema=schema,
            media_roots=tuple(roots),
            id_base=int(e.get("TA_ID_BASE", str(ID_BASE))),
            # An empty value disables merging and forwarding (cycle 16, legacy-core retired); unset means the default.
            legacy_url=e["TA_LEGACY_URL"] if "TA_LEGACY_URL" in e else DEFAULT_LEGACY_URL,
            # Services that own a copy of legacy history (cycle 8: scte35-service). After legacy answered 200 for scope=all the facade calls
            # POST <url>/v1/admin/purge on each, so "clean all" also removes their native rows. Default [] = no fan-out (N-1 safe).
            db_owners=tuple(owners),
            files_url=e["TA_FILES_URL"] if "TA_FILES_URL" in e else DEFAULT_FILES_URL,
            nats_url=e["TA_NATS_URL"] if "TA_NATS_URL" in e else DEFAULT_NATS_URL,
            http_port=int(e.get("TA_HTTP_PORT", "8080")),
            heartbeat_s=float(e.get("TA_HEARTBEAT_S", "2")),
            stale_s=float(e.get("TA_STALE_S", "90")),
            reap_interval_s=float(e.get("TA_REAP_S", "30")),
            max_attempts=int(e.get("TA_MAX_ATTEMPTS", "3")),
            retention_days=int(e.get("TA_RETENTION_DAYS", "30")),
            version=e.get("TA_VERSION") or _version(),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            pq_dir=e.get("TA_PQ_DIR") or DEFAULT_PQ_DIR,
            cache_dir=e.get("TA_CACHE_DIR") or DEFAULT_CACHE_DIR,
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("TA_DB_URL is not set")
