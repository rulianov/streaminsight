"""Environment configuration (one image serves the API, the ingest and the migrate Job)."""
from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass

DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
ID_BASE = 1_000_000_000
BLOCK = 1024                      # ids per anti-entropy block; equals BRIDGE_BLOCK (the bridge refuses any other value)


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("scte35-service")
    except Exception:
        return "0"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    id_base: int
    legacy_url: str
    legacy_fallback: bool
    nats_url: str
    stream: str
    subject_filter: str
    resync_subject: str
    http_port: int
    retention_days: int
    anti_entropy_s: float
    max_lag_for_antientropy: int
    batch_max: int
    batch_ms: float
    ingest_start: str            # "first": replay the retained stream on the first start (default); "new": only messages after it
    version: str
    pod_name: str
    db_pool: int = 4                  # persistent read connections of the API per pod (0 = a fresh connection per request, as 1.0.1)
    pool_max_idle_s: float = 120.0
    encode_cache_mb: float = 16.0     # memo of encoded list rows, keyed by the full row (0 = off); cannot go stale, see store.EncodeCache
    counts_retention_days: int = 400  # cycle 22: scte35_counts_15m (report counts beyond the 30-day event rows)
    health_url: str = ""              # 2.7.0 ad marker supervision: off unless both are set
    registry_url: str = ""

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("SC_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid SC_DB_SCHEMA {schema!r}")
        start = e.get("SC_INGEST_START") or "first"
        if start not in ("first", "new"):
            raise ValueError("SC_INGEST_START must be first or new")
        return Config(
            db_url=e.get("SC_DB_URL", ""),
            db_schema=schema,
            id_base=int(e.get("SC_ID_BASE", str(ID_BASE))),
            # An empty value disables the DB-down fallback (cycle 16, legacy-core retired); unset means the default.
            legacy_url=e["SC_LEGACY_URL"] if "SC_LEGACY_URL" in e else DEFAULT_LEGACY_URL,
            legacy_fallback=_bool(e.get("SC_LEGACY_FALLBACK"), True),
            nats_url=e["SC_NATS_URL"] if "SC_NATS_URL" in e else DEFAULT_NATS_URL,
            stream=e.get("SC_STREAM", "EVENTS"),
            subject_filter=e.get("SC_SUBJECT_FILTER", "si.v1.scte35.>"),
            resync_subject=e.get("SC_RESYNC_SUBJECT", "si.v1.legacy.bridge.resync.scte35"),
            http_port=int(e.get("SC_HTTP_PORT", "8080")),
            retention_days=int(e.get("SC_RETENTION_DAYS", "30")),
            counts_retention_days=max(1, int(e.get("SC_COUNTS_RETENTION_DAYS") or "400")),
            anti_entropy_s=float(e.get("SC_ANTI_ENTROPY_S", "60")),
            max_lag_for_antientropy=int(e.get("SC_ANTI_ENTROPY_MAX_LAG", "100")),
            batch_max=int(e.get("SC_BATCH_MAX", "500")),
            batch_ms=float(e.get("SC_BATCH_MS", "50")),
            ingest_start=start,
            version=e.get("SC_VERSION") or _version(),
            health_url=e.get("SC_HEALTH_URL", ""),
            registry_url=e.get("SC_REGISTRY_URL", ""),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            db_pool=int(e.get("SC_DB_POOL", "4")),
            pool_max_idle_s=float(e.get("SC_DB_POOL_MAX_IDLE_S", "120")),
            encode_cache_mb=float(e.get("SC_ENCODE_CACHE_MB", "16")),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("SC_DB_URL is not set")
