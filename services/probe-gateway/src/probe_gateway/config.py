"""Environment configuration of probe-gateway (design 5, 7)."""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field

DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("probe-gateway")
    except Exception:
        return "0"


def _float(env: dict[str, str], name: str, default: float) -> float:
    value = env.get(name)
    return float(value) if value not in (None, "") else default


@dataclass(frozen=True)
class Config:
    namespace: str = "streaminsight-ingest"
    legacy_url: str = DEFAULT_LEGACY_URL          # fallback.url: engine=legacy sources and every unknown path
    history_url: str = ""                         # history.url: /bitrates /srt /series (default legacy-core; metrics-service after cycle 9)
    registry_url: str = ""                        # route.methodSplit=false: POST/DELETE /api/streams* are handed to the registry
    nats_url: str = DEFAULT_NATS_URL
    http_port: int = 8080
    proxy_timeout_s: float = 75.0                 # capture/record: legacy's RPC timeout is 70 s (receiver.py:252)
    fast_timeout_s: float = 10.0                  # thumbnail, pidstats
    history_timeout_s: float = 60.0
    thumb_ttl_s: float = 1.0                      # THUMBNAIL_INTERVAL_S
    version: str = field(default_factory=_version)
    pod_name: str = field(default_factory=socket.gethostname)

    @property
    def history(self) -> str:
        return self.history_url or self.legacy_url

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        return Config(
            namespace=env.get("PG_NAMESPACE", "streaminsight-ingest"),
            legacy_url=env.get("PG_LEGACY_URL", DEFAULT_LEGACY_URL).rstrip("/"),
            history_url=env.get("PG_HISTORY_URL", "").rstrip("/"),
            registry_url=env.get("PG_REGISTRY_URL", "").rstrip("/"),
            nats_url=env.get("PG_NATS_URL", DEFAULT_NATS_URL),
            http_port=int(env.get("PG_HTTP_PORT") or 8080),
            proxy_timeout_s=_float(env, "PG_PROXY_TIMEOUT_S", 75.0),
            fast_timeout_s=_float(env, "PG_FAST_TIMEOUT_S", 10.0),
            history_timeout_s=_float(env, "PG_HISTORY_TIMEOUT_S", 60.0),
            thumb_ttl_s=_float(env, "PG_THUMB_TTL_S", 1.0),
            pod_name=env.get("POD_NAME") or socket.gethostname(),
            version=env.get("PG_VERSION") or _version(),
        )
