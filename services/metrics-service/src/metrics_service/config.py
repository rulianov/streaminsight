"""Environment configuration (MS_*). One image serves the API, the writer, the rollup and partition CronJobs and the migrate Job."""
from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass

DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_PROBE_URL = "http://probe-gateway.streaminsight-staging.svc"
DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
ORIGIN_LEGACY, ORIGIN_PROBE = 1, 2
SYNC_COMMIT_VALUES = ("off", "local", "on")


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("metrics-service")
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
    legacy_url: str
    probe_url: str
    legacy_fallback: bool
    nats_url: str
    stream: str
    subject_filter: str
    resync_subject: str
    http_port: int
    raw_retention_hours: int
    retention_days: int
    anti_entropy_s: float
    anti_entropy_all_s: float
    max_lag_for_antientropy_s: float
    batch_max: int
    batch_ms: float
    ingest_start: str            # "first": replay the retained stream on the first start (default); "new": only messages after it
    version: str
    pod_name: str
    db_pool: int = 4
    registry_url: str = ""            # source-registry: which channels exist ("" = not asked)
    pool_max_idle_s: float = 30.0     # 1.1.1: psycopg_pool closes ONE idle connection per max_idle tick (3 -> 1 takes up to 3 ticks); 120 s meant up to 6 min
    live_timeout_s: float = 10.0
    status_cache_s: float = 5.0
    probe_fresh_s: float = 60.0
    partitions_ahead_hours: int = 48
    partitions_ahead_days: int = 7
    rollup_lag_s: float = 120.0
    rollup_budget_s: float = 200.0
    poison_max_attempts: int = 5
    db_pool_max: int = 0              # hard cap of PostgreSQL connections per pod; 0 = uncapped (1.0.x behaviour)
    db_pool_timeout_s: float = 5.0
    http_max_inflight: int = 32       # concurrent API requests per pod; above it 503 at once (0 = unlimited)
    http_backlog: int = 128           # listen() backlog of the API and writer HTTP servers (socketserver's default is 5: SYN drops, 1/3/7 s client retransmits)
    writer_sync_commit: str = "off"   # synchronous_commit of the writer's applier session only; the cursor is in the same transaction, so a lost commit is replayed
    switch_interval_s: float = 0.001  # API: sys.setswitchinterval (CPython default 5 ms): handler threads waking from a pool wait need the GIL while a few threads serialise big answers
    housekeeping_thread: bool = True # writer: status, resync poll, partitions and anti-entropy run in their own thread, never on the ingest loop
    # cycle 22 (1.2.0): report aggregates (report_15m, report_intervals) computed by the rollup CronJob after the 1-minute rollup
    report_enabled: bool = True
    report_lag_s: float = 90.0        # a quarter hour is rolled up once it ended this long ago (the monolith's lag)
    report_retention_days: int = 400  # report rows (design 4.2: `report_retention_days`)
    report_max_windows: int = 672     # live quarter hours per source per run (7 days: catches up after a long stop)

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("MS_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid MS_DB_SCHEMA {schema!r}")
        start = e.get("MS_INGEST_START") or "first"
        if start not in ("first", "new"):
            raise ValueError("MS_INGEST_START must be first or new")
        raw_hours = int(e.get("MS_RAW_RETENTION_HOURS", "192"))
        if raw_hours < 1:
            raise ValueError("MS_RAW_RETENTION_HOURS must be at least 1")
        sync_commit = (e.get("MS_WRITER_SYNC_COMMIT") or "off").strip().lower()
        if sync_commit not in SYNC_COMMIT_VALUES:
            raise ValueError(f"MS_WRITER_SYNC_COMMIT must be one of {', '.join(SYNC_COMMIT_VALUES)}")
        return Config(
            db_url=e.get("MS_DB_URL", ""),
            registry_url=e.get("MS_REGISTRY_URL", ""),
            db_schema=schema,
            legacy_url=e["MS_LEGACY_URL"] if "MS_LEGACY_URL" in e else DEFAULT_LEGACY_URL,
            probe_url=e["MS_PROBE_URL"] if "MS_PROBE_URL" in e else DEFAULT_PROBE_URL,
            legacy_fallback=_bool(e.get("MS_LEGACY_FALLBACK"), True),
            nats_url=e["MS_NATS_URL"] if "MS_NATS_URL" in e else DEFAULT_NATS_URL,
            stream=e.get("MS_STREAM", "TELEMETRY"),
            subject_filter=e.get("MS_SUBJECT_FILTER", "si.v1.telemetry.>"),
            resync_subject=e.get("MS_RESYNC_SUBJECT", "si.v1.legacy.bridge.resync.metrics"),
            http_port=int(e.get("MS_HTTP_PORT", "8080")),
            raw_retention_hours=raw_hours,
            retention_days=int(e.get("MS_RETENTION_DAYS", "30")),
            anti_entropy_s=float(e.get("MS_ANTI_ENTROPY_S", "60")),
            anti_entropy_all_s=float(e.get("MS_ANTI_ENTROPY_ALL_S", "3600")),
            max_lag_for_antientropy_s=float(e.get("MS_ANTI_ENTROPY_MAX_LAG_S", "5")),
            batch_max=int(e.get("MS_BATCH_MAX", "1000")),
            batch_ms=float(e.get("MS_BATCH_MS", "100")),
            poison_max_attempts=max(1, int(e.get("MS_POISON_MAX_ATTEMPTS", "5"))),
            ingest_start=start,
            version=e.get("MS_VERSION") or _version(),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            db_pool=int(e.get("MS_DB_POOL", "4")),
            pool_max_idle_s=float(e.get("MS_DB_POOL_MAX_IDLE_S") or "30"),         # `or`: an upgrade with --reuse-values renders the new chart keys as ""
            live_timeout_s=float(e.get("MS_LIVE_TIMEOUT_S", "10")),
            status_cache_s=float(e.get("MS_STATUS_CACHE_S", "5")),
            probe_fresh_s=float(e.get("MS_PROBE_FRESH_S", "60")),
            partitions_ahead_hours=int(e.get("MS_PARTITIONS_AHEAD_HOURS", "48")),
            partitions_ahead_days=int(e.get("MS_PARTITIONS_AHEAD_DAYS", "7")),
            rollup_lag_s=float(e.get("MS_ROLLUP_LAG_S", "120")),
            rollup_budget_s=float(e.get("MS_ROLLUP_BUDGET_S", "200")),
            db_pool_max=int(e.get("MS_DB_POOL_MAX", "0")),
            db_pool_timeout_s=float(e.get("MS_DB_POOL_TIMEOUT_S", "5")),
            http_max_inflight=int(e.get("MS_HTTP_MAX_INFLIGHT", "32")),
            http_backlog=max(5, int(e.get("MS_HTTP_BACKLOG") or "128")),
            writer_sync_commit=sync_commit,
            switch_interval_s=max(0.0001, float(e.get("MS_SWITCH_INTERVAL_S") or "0.001")),
            housekeeping_thread=_bool(e.get("MS_HOUSEKEEPING_THREAD"), True),
            report_enabled=_bool(e.get("MS_REPORT_ENABLED"), True),
            report_lag_s=float(e.get("MS_REPORT_LAG_S") or "90"),
            report_retention_days=max(1, int(e.get("MS_REPORT_RETENTION_DAYS") or "400")),
            report_max_windows=max(1, int(e.get("MS_REPORT_MAX_WINDOWS") or "672")),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("MS_DB_URL is not set")
