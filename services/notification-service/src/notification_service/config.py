"""Environment configuration (env `NT_*`, design 2.1). One image serves `run` (API + Lease + dispatcher), `migrate` and `import`."""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from dataclasses import dataclass

DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("notification-service")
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
    nats_url: str
    stream: str
    alarm_subject: str
    health_subject: str
    kv_state: str
    kv_bridge: str
    bridge_key: str
    namespace: str
    ingest_namespace: str
    lease_name: str
    lease_duration_s: float
    lease_renew_s: float
    lease_retry_s: float
    secret_name: str
    default_instance: str
    server_timezone: str
    agent_version: str
    max_alarm_age_s: float
    feed_stale_s: float
    probe_stale_s: float
    indoubt_policy: str
    retry: str
    heartbeat_requires_healthy: bool
    test_mode: bool
    test_redirect: str
    smtp_timeout_s: float
    test_smtp_redirect: str
    test_graph_redirect: str
    http_port: int
    db_pool_max: int
    db_pool_api: int
    db_pool_timeout_s: float
    tick_s: float
    batch_max: int
    cr_poll_s: float
    drain_s: float
    reports_url: str                                       # report-service: the maintenance calendar ("" = none)
    version: str
    pod_name: str
    incidents_url: str = ""                                # alarm-service: the incidents ("" = none)
    cluster_cidrs: tuple[str, ...] = ()                    # pod and Service ranges: a webhook is not sent there
    webhooks_in_cluster: bool = True                       # ... unless networkPolicy.extraEgress opened a way (never to NATS/PostgreSQL)

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("NT_DB_SCHEMA", "notify")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid NT_DB_SCHEMA {schema!r}")
        policy = e.get("NT_INDOUBT_POLICY", "resend")
        if policy not in ("resend", "drop"):
            raise ValueError("NT_INDOUBT_POLICY must be resend or drop")
        retry = e.get("NT_RETRY", "parity")
        if retry not in ("parity", "extended"):
            raise ValueError("NT_RETRY must be parity or extended")
        test_mode, redirect = _bool(e.get("NT_TEST_MODE"), False), e.get("NT_TEST_REDIRECT", "")
        if redirect and not test_mode:
            raise ValueError("NT_TEST_REDIRECT is refused unless NT_TEST_MODE=true")
        smtp_redirect, graph_redirect = e.get("NT_TEST_SMTP_REDIRECT", ""), e.get("NT_TEST_GRAPH_REDIRECT", "")
        if (smtp_redirect or graph_redirect) and not test_mode:
            raise ValueError("NT_TEST_SMTP_REDIRECT and NT_TEST_GRAPH_REDIRECT are refused unless NT_TEST_MODE=true")
        if smtp_redirect and not re.fullmatch(r"[A-Za-z0-9.-]+:\d{1,5}", smtp_redirect):
            raise ValueError("NT_TEST_SMTP_REDIRECT must be host:port")
        if graph_redirect and not re.fullmatch(r"https?://[^\s/]+", graph_redirect.rstrip("/")):
            raise ValueError("NT_TEST_GRAPH_REDIRECT must be http(s)://host[:port]")
        smtp_timeout = float(e.get("NT_SMTP_TIMEOUT_S", "10"))
        if not 1 <= smtp_timeout <= 60:
            raise ValueError("NT_SMTP_TIMEOUT_S must be between 1 and 60")
        from zoneinfo import ZoneInfo
        ZoneInfo(e.get("NT_SERVER_TIMEZONE", "America/New_York") or "America/New_York")     # fail at start on an unknown zone
        if int(e.get("NT_DB_POOL_MAX", "5")) < 2 or not 1 <= int(e.get("NT_DB_POOL_API", "2")) < int(e.get("NT_DB_POOL_MAX", "5")):
            raise ValueError("NT_DB_POOL_MAX must be >= 2 and 1 <= NT_DB_POOL_API < NT_DB_POOL_MAX")
        pod = e.get("POD_NAME") or socket.gethostname()
        return Config(
            db_url=e.get("NT_DB_URL", e.get("NT_DB_DSN", "")),
            db_schema=schema,
            nats_url=e["NT_NATS_URL"] if "NT_NATS_URL" in e else DEFAULT_NATS_URL,
            stream=e.get("NT_STREAM", "EVENTS"),
            alarm_subject=e.get("NT_ALARM_SUBJECT", "si.v1.alarm.recorded"),
            health_subject=e.get("NT_HEALTH_SUBJECT", "si.v1.health.event"),
            kv_state=e.get("NT_KV_SOURCE_STATE", "SOURCE_STATE"),
            kv_bridge=e.get("NT_KV_BRIDGE", "SI_LEGACY_BRIDGE"),
            bridge_key=e.get("NT_KV_BRIDGE_KEY", "status"),
            namespace=e.get("POD_NAMESPACE", e.get("NT_NAMESPACE", "streaminsight-staging")),
            ingest_namespace=e.get("NT_INGEST_NAMESPACE", "streaminsight-ingest"),
            lease_name=e.get("NT_LEASE_NAME", "notification-service"),
            lease_duration_s=float(e.get("NT_LEASE_DURATION_S", "15")),
            lease_renew_s=float(e.get("NT_LEASE_RENEW_S", "10")),
            lease_retry_s=float(e.get("NT_LEASE_RETRY_S", "2")),
            secret_name=e.get("NT_SECRET_NAME", "si-notify-webhooks"),
            default_instance=e.get("NT_DEFAULT_INSTANCE", "localhost.localdomain"),
            server_timezone=e.get("NT_SERVER_TIMEZONE", "America/New_York") or "America/New_York",     # production reference zone (EST -0500)
            agent_version=e.get("NT_AGENT_VERSION", "0.16.2"),
            max_alarm_age_s=float(e.get("NT_MAX_ALARM_AGE_S", "3600")),
            feed_stale_s=float(e.get("NT_FEED_STALE_S", "10")),
            probe_stale_s=float(e.get("NT_PROBE_STALE_S", "10")),
            indoubt_policy=policy,
            retry=retry,
            heartbeat_requires_healthy=_bool(e.get("NT_HEARTBEAT_REQUIRES_HEALTHY"), True),
            test_mode=test_mode,
            test_redirect=redirect.rstrip("/"),
            smtp_timeout_s=smtp_timeout,
            test_smtp_redirect=smtp_redirect,
            test_graph_redirect=graph_redirect.rstrip("/"),
            http_port=int(e.get("NT_HTTP_PORT", "8080")),
            db_pool_max=int(e.get("NT_DB_POOL_MAX", "5")),          # hard cap of PostgreSQL connections per pod (si-pg max_connections is shared by every service)
            db_pool_api=int(e.get("NT_DB_POOL_API", "2")),          # of which for HTTP request threads; the rest is the leader loop, senders and heartbeat
            db_pool_timeout_s=float(e.get("NT_DB_POOL_TIMEOUT_S", "5")),
            tick_s=float(e.get("NT_TICK_S", "0.5")),
            batch_max=int(e.get("NT_BATCH_MAX", "500")),
            cr_poll_s=float(e.get("NT_CR_POLL_S", "5")),
            drain_s=float(e.get("NT_DRAIN_S", "10")),
            reports_url=e.get("NT_REPORTS_URL", "http://report-service.streaminsight-staging.svc"),
            version=e.get("NT_VERSION") or _version(),
            pod_name=pod,
            incidents_url=e.get("NT_INCIDENTS_URL", "http://alarm-service-api.streaminsight-staging.svc").rstrip("/"),
            cluster_cidrs=tuple(str(ipaddress.ip_network(c.strip())) for c in e.get("NT_CLUSTER_CIDRS", "").split(",") if c.strip()),
            webhooks_in_cluster=_bool(e.get("NT_WEBHOOKS_IN_CLUSTER"), True),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("NT_DB_URL is not set")

    @property
    def identity(self) -> str:
        return self.pod_name
