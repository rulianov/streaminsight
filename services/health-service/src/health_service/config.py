"""Environment configuration (env `HS_*`, design 4). One image serves `run` (API + Lease + engine) and `migrate`."""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from typing import Any

DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("health-service")
    except Exception:                                              # noqa: BLE001
        return "0"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


DEFAULT_OWNERS: list[dict[str, Any]] = [
    {"name": "legacy-core", "url": "http://legacy-core.streaminsight-ingest.svc.cluster.local", "kind": "legacy"},
    {"name": "ts-analysis", "url": "http://ts-analysis-api.streaminsight-ingest.svc", "kind": "purge", "map": {"analyses": "analyses"}},
    {"name": "alarm-service", "url": "http://alarm-service-api.streaminsight-staging.svc", "kind": "purge", "map": {"alarms": "alarms"}},
    {"name": "scte35-service", "url": "http://scte35-service-api.streaminsight-staging.svc", "kind": "purge", "map": {"scte35": "scte35"}},
    {"name": "metrics-service", "url": "http://metrics-service-api.streaminsight-staging.svc", "kind": "purge",
     "map": {"samples_1s": "metrics", "pid_1m": "pid_metrics", "srt_1m": "srt_metrics"}},
]
CACHE_LABELS = {"proxy": "MP4 proxies", "frames": "Decoded frames", "alignment": "Old alignment files (unused)", "align": "Alignment signatures",
                "media-jobs": "Media job results", "index": "Frame indexes", "audio": "Audio", "pq-jobs": "PQ job results", "hdr": "HDR",
                ".trash": "Being deleted (cache cleaner)", ".catalog.sqlite": "Cache catalog"}   # cycle 24: same as the monolith's


def _cache_owners(text: str | None) -> list[dict[str, Any]]:
    from .cachemgmt import owners_from_env
    return owners_from_env(text)
# Cycle 19: folders sized for the Health page "Disk usage" band; each PVC is mounted ONCE at its root (chart `volumes`). Nested folders belong to the
# most specific category, so `media_other` is what is left on si-media.
DEFAULT_STORAGE: list[dict[str, Any]] = [
    {"key": "captures", "label": "Captures", "claim": "si-media", "mount": "/mnt/si-media", "subdir": "captures"},
    {"key": "uploads", "label": "Uploads", "claim": "si-media", "mount": "/mnt/si-media", "subdir": "uploads"},
    {"key": "pq", "label": "PQ files", "claim": "si-media", "mount": "/mnt/si-media", "subdir": "pq", "breakdown": True,
     "labels": {"references": "References", "outputs": "Outputs"}},
    {"key": "media_other", "label": "Other on si-media", "claim": "si-media", "mount": "/mnt/si-media", "subdir": "", "breakdown": True},
    {"key": "cache", "label": "Media inspector cache", "claim": "media-inspector-cache", "mount": "/mnt/media-inspector-cache", "subdir": "",
     "breakdown": True, "labels": CACHE_LABELS},
]
DEFAULT_DISKS: list[dict[str, str]] = [
    {"label": "Captures", "logical": "pvc:si-media/captures", "mount": "/mnt/si-media/captures"},
    {"label": "Uploads", "logical": "pvc:si-media/uploads", "mount": "/mnt/si-media/uploads"},
    {"label": "Cache", "logical": "pvc:media-inspector-cache", "mount": "/mnt/media-inspector-cache"},
]


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    nats_url: str
    kv_node_state: str
    kv_source_state: str
    kv_bridge: str
    bridge_key: str
    namespace: str
    ingest_namespace: str
    app_namespaces: tuple[str, ...]
    lease_name: str
    lease_duration_s: float
    lease_renew_s: float
    lease_retry_s: float
    event_subject_live: str
    event_subject_shadow: str
    initial_event_subject: str
    stream: str
    primary_node: str
    node_in_message: str
    retention_days: int
    server_timezone: str
    notification_url: str
    alarm_url: str
    analysis_url: str
    registry_url: str
    owners: tuple[dict[str, Any], ...]
    disks: tuple[dict[str, str], ...]
    product_version: str
    rmem_min: int
    flag_rmem_max_low: bool
    flag_node_stale: bool
    flag_source_unschedulable: bool
    flag_service_crash: bool
    stale_node_s: float
    sample_stale_s: float
    feed_stale_s: float
    probe_stale_s: float
    http_port: int
    db_pool_max: int
    db_pool_api: int
    db_pool_timeout_s: float
    db_tcp_user_timeout_ms: int          # silent network loss: the kernel drops a connection with unacknowledged data after this long (D-8)
    tick_s: float
    drain_s: float
    http_grace_s: float                  # SIGTERM -> the HTTP server keeps answering (readiness 503, Connection: close) this long, so endpoints and the Gateway drop the pod first
    http_inflight_s: float               # then waits at most this long for the requests being handled
    clean_legacy_timeout_s: float
    clean_owner_timeout_s: float
    kube_poll_s: float
    version: str
    pod_name: str
    kv_source_detail: str = "SOURCE_DETAIL"   # containers C3: PID detail of over-size states ("" disables the watch)
    telemetry_recent_s: float = 600.0    # cycle 19: receiver telemetry losses newer than this are "recent" (Health page alert)
    storage: tuple[dict[str, Any], ...] = ()
    storage_interval_s: float = 900.0
    storage_timeout_s: float = 120.0
    storage_max_entries: int = 2_000_000
    storage_postgres: bool = True
    storage_jetstream: bool = True
    reports_url: str = "http://report-service.streaminsight-staging.svc"     # 2.3.0: the maintenance calendar ("" = none)
    cache_owners: tuple[dict[str, Any], ...] = ()     # cycle 24: media-cache owners (HS_CACHE_OWNERS), Admin > Maintenance
    cache_timeout_s: float = 30.0
    cache_clean_timeout_s: float = 600.0

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("HS_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid HS_DB_SCHEMA {schema!r}")
        pool_max, pool_api = int(e.get("HS_DB_POOL_MAX", "5")), int(e.get("HS_DB_POOL_API", "2"))
        if pool_max < 2 or not 1 <= pool_api < pool_max:
            raise ValueError("HS_DB_POOL_MAX must be >= 2 and 1 <= HS_DB_POOL_API < HS_DB_POOL_MAX")
        if pool_max > 5:
            raise ValueError("HS_DB_POOL_MAX is hard-capped at 5 per pod (si-pg max_connections is shared by every service)")
        from zoneinfo import ZoneInfo
        server_tz = e.get("HS_SERVER_TIMEZONE", "America/New_York") or "America/New_York"
        ZoneInfo(server_tz)                                        # fail at start on an unknown zone
        initial = e.get("HS_EVENT_SUBJECT", "shadow")
        if initial not in ("shadow", "live"):
            raise ValueError("HS_EVENT_SUBJECT must be shadow or live")
        nim = e.get("HS_NODE_IN_MESSAGE", "auto")
        if nim not in ("auto", "always", "never"):
            raise ValueError("HS_NODE_IN_MESSAGE must be auto, always or never")
        app_ns = tuple(x.strip() for x in e.get("HS_APP_NAMESPACES", "streaminsight-staging,streaminsight-ingest,streaminsight-data").split(",") if x.strip())
        pod = e.get("POD_NAME") or socket.gethostname()
        owners = json.loads(e["HS_OWNERS"]) if e.get("HS_OWNERS") else DEFAULT_OWNERS
        for o in owners:
            if o.get("kind") not in ("legacy", "purge") or not o.get("name") or not o.get("url"):
                raise ValueError('HS_OWNERS entries need name, url and kind ("legacy" | "purge")')
        disks = json.loads(e["HS_DISKS"]) if "HS_DISKS" in e else DEFAULT_DISKS
        storage = json.loads(e["HS_STORAGE_CATEGORIES"]) if "HS_STORAGE_CATEGORIES" in e else DEFAULT_STORAGE
        for c in storage:
            if not c.get("key") or not c.get("mount"):
                raise ValueError("HS_STORAGE_CATEGORIES entries need key and mount")
        return Config(
            db_url=e.get("HS_DB_URL", ""),
            db_schema=schema,
            nats_url=e["HS_NATS_URL"] if "HS_NATS_URL" in e else DEFAULT_NATS_URL,
            kv_node_state=e.get("HS_KV_NODE_STATE", "NODE_STATE"),
            kv_source_state=e.get("HS_KV_SOURCE_STATE", "SOURCE_STATE"),
            kv_bridge=e.get("HS_KV_BRIDGE", "SI_LEGACY_BRIDGE"),
            kv_source_detail=e["HS_KV_SOURCE_DETAIL"] if "HS_KV_SOURCE_DETAIL" in e else "SOURCE_DETAIL",
            bridge_key=e.get("HS_KV_BRIDGE_KEY", "status"),
            namespace=e.get("POD_NAMESPACE", e.get("HS_NAMESPACE", "streaminsight-ingest")),
            ingest_namespace=e.get("HS_INGEST_NAMESPACE", "streaminsight-ingest"),
            app_namespaces=app_ns,
            lease_name=e.get("HS_LEASE_NAME", "health-service"),
            lease_duration_s=float(e.get("HS_LEASE_DURATION_S", "15")),
            lease_renew_s=float(e.get("HS_LEASE_RENEW_S", "10")),
            lease_retry_s=float(e.get("HS_LEASE_RETRY_S", "2")),
            event_subject_live=e.get("HS_EVENT_SUBJECT_LIVE", "si.v1.health.event"),
            event_subject_shadow=e.get("HS_EVENT_SUBJECT_SHADOW", "si.v1.health.shadow.event"),
            initial_event_subject=initial,
            stream=e.get("HS_STREAM", "EVENTS"),
            primary_node=e.get("HS_PRIMARY_NODE", ""),
            node_in_message=nim,
            retention_days=int(e.get("HS_RETENTION_DAYS", "30")),
            server_timezone=server_tz,
            notification_url=e.get("HS_NOTIFICATION_URL", "http://notification-service.streaminsight-staging.svc"),
            alarm_url=e.get("HS_ALARM_URL", "http://alarm-service-api.streaminsight-staging.svc"),
            analysis_url=e.get("HS_ANALYSIS_URL", "http://ts-analysis-api.streaminsight-ingest.svc"),
            reports_url=e.get("HS_REPORTS_URL", "http://report-service.streaminsight-staging.svc"),
            registry_url=e.get("HS_REGISTRY_URL", "http://source-registry-api.streaminsight-staging.svc"),
            owners=tuple(owners),
            disks=tuple(disks),
            product_version=e.get("HS_PRODUCT_VERSION", ""),
            rmem_min=int(e.get("HS_RMEM_MIN", "134217728")),
            flag_rmem_max_low=_bool(e.get("HS_RULE_RMEM_MAX_LOW"), True),
            flag_node_stale=_bool(e.get("HS_RULE_NODE_STALE"), True),
            flag_source_unschedulable=_bool(e.get("HS_RULE_SOURCE_UNSCHEDULABLE"), False),
            flag_service_crash=_bool(e.get("HS_RULE_SERVICE_CRASH"), True),
            stale_node_s=float(e.get("HS_NODE_STALE_S", "30")),
            sample_stale_s=float(e.get("HS_SAMPLE_STALE_S", "15")),
            feed_stale_s=float(e.get("HS_FEED_STALE_S", "10")),
            probe_stale_s=float(e.get("HS_PROBE_STALE_S", "10")),
            http_port=int(e.get("HS_HTTP_PORT", "8080")),
            db_pool_max=pool_max,
            db_pool_api=pool_api,
            db_pool_timeout_s=float(e.get("HS_DB_POOL_TIMEOUT_S", "5")),
            db_tcp_user_timeout_ms=int(e.get("HS_DB_TCP_USER_TIMEOUT_MS", "6000")),
            tick_s=float(e.get("HS_TICK_S", "1")),
            drain_s=float(e.get("HS_DRAIN_S", "5")),
            http_grace_s=float(e.get("HS_HTTP_GRACE_S", "6")),
            http_inflight_s=float(e.get("HS_HTTP_INFLIGHT_S", "10")),
            clean_legacy_timeout_s=float(e.get("HS_CLEAN_LEGACY_TIMEOUT_S", "120")),
            clean_owner_timeout_s=float(e.get("HS_CLEAN_OWNER_TIMEOUT_S", "30")),
            cache_owners=tuple(_cache_owners(e["HS_CACHE_OWNERS"])) if e.get("HS_CACHE_OWNERS") else (),   # chart sets it
            cache_timeout_s=float(e.get("HS_CACHE_TIMEOUT_S", "30")),
            cache_clean_timeout_s=float(e.get("HS_CACHE_CLEAN_TIMEOUT_S", "600")),
            kube_poll_s=float(e.get("HS_KUBE_POLL_S", "5")),
            version=e.get("HS_VERSION") or _version(),
            pod_name=pod,
            telemetry_recent_s=float(e.get("HS_TELEMETRY_RECENT_S", "600")),
            storage=tuple(storage),
            storage_interval_s=float(e.get("HS_STORAGE_SCAN_INTERVAL_S", "900")),
            storage_timeout_s=float(e.get("HS_STORAGE_SCAN_TIMEOUT_S", "120")),
            storage_max_entries=int(e.get("HS_STORAGE_SCAN_MAX_ENTRIES", "2000000")),
            storage_postgres=_bool(e.get("HS_STORAGE_POSTGRES"), True),
            storage_jetstream=_bool(e.get("HS_STORAGE_JETSTREAM"), True),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("HS_DB_URL is not set")

    @property
    def identity(self) -> str:
        return self.pod_name

    @property
    def product(self) -> str:
        return self.product_version or self.version
