"""Environment configuration (design 2.2). One image serves `api`, `follower` and `adopt-check`."""
from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, field

DEFAULT_LEGACY_URL = "http://legacy-core.streaminsight-ingest.svc.cluster.local"
DEFAULT_PROBE_GATEWAY_URL = "http://probe-gateway.streaminsight-staging.svc"


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("source-registry")
    except Exception:
        return "0"


def _float(env: dict[str, str], name: str, default: float) -> float:
    value = env.get(name)
    return float(value) if value not in (None, "") else default


def _int(env: dict[str, str], name: str, default: int) -> int:
    value = env.get(name)
    return int(value) if value not in (None, "") else default


@dataclass(frozen=True)
class Config:
    mode: str = "mirror"                       # mirror | primary
    namespace: str = "streaminsight-ingest"
    legacy_url: str = DEFAULT_LEGACY_URL
    mirror_wait_s: float = 3.0
    follower_stale_s: float = 30.0
    history_owners: tuple[tuple[str, str], ...] = ()          # (name, url)
    metrics_url: str = ""                      # REG_METRICS_URL: told about deleted inputs ("" = not told)
    primary_engine: str = "probe"              # REG_PRIMARY_ENGINE: engine annotation of a CR created in primary mode
    primary_record: str = "probe"              # REG_PRIMARY_RECORD (cycle 16a): record annotation of a CR created in primary mode; "" = none
    restart_timeout_s: float = 90.0            # REG_RESTART_TIMEOUT_S: wait for the replaced probe pod (reset_counters)
    probe_gateway_url: str = DEFAULT_PROBE_GATEWAY_URL
    http_port: int = 8080
    config_path: str = "/legacy/config/config.json"
    poll_s: float = 0.5
    resync_s: float = 300.0
    write_concurrency: int = 8
    mass_delete_ratio: float = 0.5
    follower_lease: str = "source-registry-follower"
    writer_lease: str = "source-registry-writer"
    journal_secret: str = "source-registry-journal"
    field_manager_api: str = "source-registry"
    field_manager_follower: str = "source-registry-follower"
    version: str = field(default_factory=_version)
    pod_name: str = field(default_factory=socket.gethostname)

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        mode = env.get("REG_MODE", "mirror") or "mirror"
        if mode not in ("mirror", "primary"):
            raise SystemExit("REG_MODE must be mirror or primary")
        owners_raw = env.get("REG_HISTORY_OWNERS", "") or "[]"
        try:
            owners = tuple((str(o["name"]), str(o["url"]).rstrip("/")) for o in json.loads(owners_raw))
        except (ValueError, KeyError, TypeError) as exc:
            raise SystemExit(f"REG_HISTORY_OWNERS must be a JSON list of {{name,url}}: {type(exc).__name__}")
        return Config(
            mode=mode,
            namespace=env.get("REG_NAMESPACE", "streaminsight-ingest"),
            legacy_url=env.get("REG_LEGACY_URL", DEFAULT_LEGACY_URL).rstrip("/"),
            mirror_wait_s=_float(env, "REG_MIRROR_WAIT_S", 3.0),
            follower_stale_s=_float(env, "REG_FOLLOWER_STALE_S", 30.0),
            history_owners=owners,
            metrics_url=env.get("REG_METRICS_URL", "").rstrip("/"),
            primary_engine=env.get("REG_PRIMARY_ENGINE", "probe") or "probe",
            primary_record=env.get("REG_PRIMARY_RECORD", "probe") if env.get("REG_PRIMARY_RECORD") is not None else "probe",
            restart_timeout_s=_float(env, "REG_RESTART_TIMEOUT_S", 90.0),
            probe_gateway_url=env.get("REG_PROBE_GATEWAY_URL", DEFAULT_PROBE_GATEWAY_URL).rstrip("/"),
            http_port=_int(env, "REG_HTTP_PORT", 8080),
            config_path=env.get("FOL_CONFIG_PATH", "/legacy/config/config.json"),
            poll_s=_float(env, "FOL_POLL_S", 0.5),
            resync_s=_float(env, "FOL_RESYNC_S", 300.0),
            write_concurrency=max(1, _int(env, "FOL_WRITE_CONCURRENCY", 8)),
            mass_delete_ratio=_float(env, "FOL_MASS_DELETE_RATIO", 0.5),
            pod_name=env.get("POD_NAME") or socket.gethostname(),
            version=env.get("REG_VERSION") or _version(),
        )
