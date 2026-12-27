"""Environment configuration (one image serves the API, the ingest and the migrate Job)."""
from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass

DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
ID_BASE = 1_000_000_000
DEFAULT_HEALTH_URL = "http://health-service.streaminsight-ingest.svc.cluster.local"
DEFAULT_SOURCES_URL = "http://source-registry-api.streaminsight-staging.svc.cluster.local"
BLOCK = 1024                      # ids per anti-entropy block; equals BRIDGE_BLOCK (the bridge refuses any other value)


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("alarm-service")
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
    publish_recorded: bool
    batch_max: int
    batch_ms: float
    version: str
    pod_name: str
    db_pool_max: int = 0              # hard cap of PostgreSQL connections per pod; 0 = unpooled (1.0.x behaviour)
    db_pool_timeout_s: float = 5.0
    http_max_inflight: int = 32       # concurrent API requests per pod; above it 503 at once (0 = unlimited)
    db_pool_max_idle_s: float = 30.0  # 1.1.1: psycopg_pool closes ONE idle connection per max_idle tick (3 -> 1 takes up to 3 ticks); 120 s meant up to 6 min
    http_backlog: int = 128           # listen() backlog of the HTTP servers (socketserver's default is 5: SYN drops, 1/3/7 s client retransmits)
    counts_retention_days: int = 400  # cycle 22: alarm_counts_15m (report counts beyond the 30-day alarm rows)

    health_url: str = DEFAULT_HEALTH_URL    # 2.7.0: channel states for the incidents
    sources_url: str = DEFAULT_SOURCES_URL  # 2.7.0: links between channels

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("AL_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid AL_DB_SCHEMA {schema!r}")
        return Config(
            db_url=e.get("AL_DB_URL", ""),
            db_schema=schema,
            id_base=int(e.get("AL_ID_BASE", str(ID_BASE))),
            # An empty value disables the DB-down fallback (cycle 16, legacy-core retired); unset means the default.
            legacy_url=e["AL_LEGACY_URL"] if "AL_LEGACY_URL" in e else DEFAULT_LEGACY_URL,
            legacy_fallback=_bool(e.get("AL_LEGACY_FALLBACK"), True),
            nats_url=e["AL_NATS_URL"] if "AL_NATS_URL" in e else DEFAULT_NATS_URL,
            stream=e.get("AL_STREAM", "EVENTS"),
            subject_filter=e.get("AL_SUBJECT_FILTER", "si.v1.alarm.>"),
            resync_subject=e.get("AL_RESYNC_SUBJECT", "si.v1.legacy.bridge.resync.alarms"),
            http_port=int(e.get("AL_HTTP_PORT", "8080")),
            retention_days=int(e.get("AL_RETENTION_DAYS", "30")),
            counts_retention_days=max(1, int(e.get("AL_COUNTS_RETENTION_DAYS") or "400")),
            anti_entropy_s=float(e.get("AL_ANTI_ENTROPY_S", "60")),
            max_lag_for_antientropy=int(e.get("AL_ANTI_ENTROPY_MAX_LAG", "100")),
            publish_recorded=_bool(e.get("AL_PUBLISH_RECORDED"), False),
            batch_max=int(e.get("AL_BATCH_MAX", "500")),
            batch_ms=float(e.get("AL_BATCH_MS", "50")),
            version=e.get("AL_VERSION") or _version(),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            db_pool_max=int(e.get("AL_DB_POOL_MAX", "0")),
            db_pool_timeout_s=float(e.get("AL_DB_POOL_TIMEOUT_S", "5")),
            http_max_inflight=int(e.get("AL_HTTP_MAX_INFLIGHT", "32")),
            db_pool_max_idle_s=float(e.get("AL_DB_POOL_MAX_IDLE_S") or "30"),     # `or`: an upgrade with --reuse-values renders new chart keys as ""
            http_backlog=max(5, int(e.get("AL_HTTP_BACKLOG") or "128")),
            health_url=e.get("AL_HEALTH_URL") or DEFAULT_HEALTH_URL,
            sources_url=e.get("AL_SOURCES_URL") or DEFAULT_SOURCES_URL,
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("AL_DB_URL is not set")
