"""Environment configuration (the same image serves the API and the worker)."""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOTS = [["PQ references", "/var/lib/streamscope/pq/references"],
                 ["PQ outputs", "/var/lib/streamscope/pq/outputs"],
                 ["Captures", "/var/lib/streamscope/captures"],
                 ["Uploads", "/var/lib/streamscope/uploads"]]


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    roots: tuple[tuple[str, str], ...]
    cache_exclude: str
    results_dir: str
    work_dir: str
    threads: int
    http_port: int
    heartbeat_s: float
    stale_s: float
    reap_interval_s: float
    max_attempts: int
    pod_name: str
    sig_cache_dir: str = ""
    # reports (cycle 20 W6)
    catalog_url: str = ""          # media-catalog base URL: live metadata (GET /v1/files/meta?path=, 2 s timeout)
    inspector_url: str = ""        # media-inspector base URL: worst-segment thumbnails (pq-service never decodes)
    reports_max_bytes: int = 5 << 30
    max_reports: int = 200
    report_tz: str = "UTC"
    # cycle 24: signature leases through the owner of PQ_SIG_CACHE_DIR's volume ("" = none), pin days after a job
    cache_owner_url: str = ""
    cache_pin_days: float = 14

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("PQ_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid PQ_DB_SCHEMA {schema!r}")
        roots = json.loads(e.get("PQ_ROOTS") or json.dumps(DEFAULT_ROOTS))
        if not isinstance(roots, list) or not all(isinstance(r, list) and len(r) == 2 for r in roots):
            raise ValueError("PQ_ROOTS must be a JSON list of [label, path] pairs")
        return Config(
            db_url=e.get("PQ_DB_URL", ""),
            db_schema=schema,
            roots=tuple((str(label), str(path)) for label, path in roots),
            cache_exclude=e.get("PQ_CACHE_EXCLUDE", "/var/lib/streamscope/cache"),
            results_dir=e.get("PQ_RESULTS_DIR", "/var/lib/pq-service/results"),
            work_dir=e.get("PQ_WORK_DIR", "/work"),
            threads=int(e.get("PQ_THREADS", "6")),
            http_port=int(e.get("PQ_HTTP_PORT", "8080")),
            heartbeat_s=float(e.get("PQ_HEARTBEAT_S", "2")),
            stale_s=float(e.get("PQ_STALE_S", "90")),
            reap_interval_s=float(e.get("PQ_REAP_INTERVAL_S", "30")),
            max_attempts=int(e.get("PQ_MAX_ATTEMPTS", "3")),
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            # alignment signature cache (cycle 21); default: the shared streamscope cache (read-only mount: reads
            # hit what legacy-core cached, writes are skipped). "" = per-pod cache in the work dir.
            sig_cache_dir=e.get("PQ_SIG_CACHE_DIR", e.get("PQ_CACHE_EXCLUDE", "/var/lib/streamscope/cache")),
            catalog_url=e.get("PQ_CATALOG_URL", "").rstrip("/"),
            inspector_url=e.get("PQ_INSPECTOR_URL", "").rstrip("/"),
            reports_max_bytes=int(e.get("PQ_REPORTS_MAX_BYTES", str(5 << 30))),
            max_reports=int(e.get("PQ_MAX_REPORTS", "200")),
            report_tz=e.get("PQ_REPORT_TZ", "UTC") or "UTC",
            cache_owner_url=e.get("PQ_CACHE_OWNER_URL", "").rstrip("/"),
            cache_pin_days=float(e.get("PQ_CACHE_PIN_DAYS", "14")),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("PQ_DB_URL is not set")

    def roots_paths(self) -> list[tuple[str, Path]]:
        return [(label, Path(path)) for label, path in self.roots]
