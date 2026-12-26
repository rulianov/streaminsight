"""Environment of share-service (deploy/share-service/values.yaml)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from streamscope import share


@dataclass(frozen=True)
class Config:
    bind: str
    public_port: int
    admin_port: int
    data_dir: Path
    public_url: str
    tls_cert: str
    tls_key: str
    rate_per_minute: int
    status_url: str         # health-service
    history_url: str        # metrics-service
    pictures_url: str       # probe-gateway
    reports_url: str        # report-service
    timeout_s: float

    @classmethod
    def from_env(cls, env: Any = None) -> "Config":
        e = os.environ if env is None else env
        url = lambda name: str(e.get(name) or "").strip().rstrip("/")
        cfg = cls(bind=e.get("SHARE_BIND") or "0.0.0.0", public_port=int(e.get("SHARE_PUBLIC_PORT") or 8080),
                  admin_port=int(e.get("SHARE_ADMIN_PORT") or 8081), data_dir=Path(e.get("SHARE_DATA_DIR") or "/data/shares"),
                  public_url=url("SHARE_PUBLIC_URL"), tls_cert=e.get("SHARE_TLS_CERT") or "",
                  tls_key=e.get("SHARE_TLS_KEY") or "",
                  rate_per_minute=int(e.get("SHARE_RATE_PER_MINUTE") or share.RATE_PER_MINUTE),
                  status_url=url("SHARE_STATUS_URL"), history_url=url("SHARE_HISTORY_URL"),
                  pictures_url=url("SHARE_PICTURES_URL"), reports_url=url("SHARE_REPORTS_URL"),
                  timeout_s=float(e.get("SHARE_UPSTREAM_TIMEOUT_S") or 15))
        if cfg.public_port == cfg.admin_port:
            raise SystemExit("SHARE_PUBLIC_PORT and SHARE_ADMIN_PORT must differ")
        if bool(cfg.tls_cert) != bool(cfg.tls_key):
            raise SystemExit("give both SHARE_TLS_CERT and SHARE_TLS_KEY, or neither")
        if cfg.public_url and not cfg.public_url.startswith(("http://", "https://")):
            raise SystemExit("SHARE_PUBLIC_URL must start with http:// or https://")
        if cfg.rate_per_minute < 1:
            raise SystemExit("SHARE_RATE_PER_MINUTE must be at least 1")
        return cfg
