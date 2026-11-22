"""Environment configuration (RP_*). One image serves the API (every replica; the scheduler runs in the lease holder) and the migrate Job."""
from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass

NS = "streaminsight-staging.svc"
DEFAULTS = {
    "metrics": f"http://metrics-service-api.{NS}",
    "alarms": f"http://alarm-service-api.{NS}",
    "scte35": f"http://scte35-service-api.{NS}",
    "health": f"http://health-service.{NS}",
    "notify": f"http://notification-service.{NS}",
    "sources": f"http://source-registry-api.{NS}",
}


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("report-service")
    except Exception:
        return "0"


def _float(e: dict[str, str], key: str, default: str) -> float:
    return float(e.get(key) or default)       # `or`: an upgrade with --reuse-values renders new chart keys as ""


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    http_port: int
    files_dir: str
    metrics_url: str
    alarms_url: str
    scte35_url: str
    health_url: str
    notify_url: str
    sources_url: str
    server_timezone: str
    default_instance: str
    version: str
    pod_name: str
    db_pool_max: int = 5
    db_pool_timeout_s: float = 5.0
    upstream_timeout_s: float = 60.0
    deliver_timeout_s: float = 240.0
    page_size: int = 500
    parallel: int = 4
    leader_ttl_s: float = 30.0
    leader_renew_s: float = 10.0
    scheduler_interval_s: float = 30.0
    sources_interval_s: float = 60.0
    housekeeping_interval_s: float = 3600.0
    file_days: int = 90
    history_days: int = 400
    stale_run_s: float = 1800.0
    render_slots: int = 2
    settings_cache_s: float = 30.0

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("RP_DB_SCHEMA") or "report"
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid RP_DB_SCHEMA {schema!r}")
        url = lambda key, name: (e[key] if key in e else DEFAULTS[name]).rstrip("/")      # noqa: E731 - "" disables that upstream
        return Config(
            db_url=e.get("RP_DB_URL", ""),
            db_schema=schema,
            http_port=int(e.get("RP_HTTP_PORT") or "8080"),
            files_dir=e.get("RP_FILES_DIR") or "/data/reports",
            metrics_url=url("RP_METRICS_URL", "metrics"),
            alarms_url=url("RP_ALARMS_URL", "alarms"),
            scte35_url=url("RP_SCTE35_URL", "scte35"),
            health_url=url("RP_HEALTH_URL", "health"),
            notify_url=url("RP_NOTIFY_URL", "notify"),
            sources_url=url("RP_SOURCES_URL", "sources"),
            server_timezone=e.get("RP_SERVER_TIMEZONE") or "America/New_York",
            default_instance=e.get("RP_DEFAULT_INSTANCE") or "localhost.localdomain",
            version=e.get("RP_VERSION") or _version(),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            db_pool_max=max(2, int(e.get("RP_DB_POOL_MAX") or "5")),
            db_pool_timeout_s=_float(e, "RP_DB_POOL_TIMEOUT_S", "5"),
            upstream_timeout_s=_float(e, "RP_UPSTREAM_TIMEOUT_S", "60"),
            deliver_timeout_s=_float(e, "RP_DELIVER_TIMEOUT_S", "240"),
            page_size=max(1, min(500, int(e.get("RP_PAGE_SIZE") or "500"))),
            parallel=max(1, int(e.get("RP_PARALLEL") or "4")),
            leader_ttl_s=_float(e, "RP_LEADER_TTL_S", "30"),
            leader_renew_s=_float(e, "RP_LEADER_RENEW_S", "10"),
            scheduler_interval_s=_float(e, "RP_SCHEDULER_INTERVAL_S", "30"),
            sources_interval_s=_float(e, "RP_SOURCES_INTERVAL_S", "60"),
            housekeeping_interval_s=_float(e, "RP_HOUSEKEEPING_INTERVAL_S", "3600"),
            file_days=max(1, int(e.get("RP_FILE_DAYS") or "90")),
            history_days=max(1, int(e.get("RP_HISTORY_DAYS") or "400")),
            stale_run_s=_float(e, "RP_STALE_RUN_S", "1800"),
            render_slots=max(1, int(e.get("RP_RENDER_SLOTS") or "2")),
            settings_cache_s=_float(e, "RP_SETTINGS_CACHE_S", "30"),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("RP_DB_URL is not set")
