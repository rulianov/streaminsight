"""Environment configuration (the same image serves the API, both worker classes and the migrate Job)."""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MEDIA_ROOTS = ["/var/lib/streamscope/captures", "/var/lib/streamscope/uploads"]
DEFAULT_PQ_DIR = "/var/lib/streamscope/pq"     # cycle 21: resolve_media also accepts <pq_dir>/references and /outputs
# Which job tasks each worker class claims (the legacy Semaphore(1) covers align+captions; audio runs outside it).
CLASS_TASKS = {"media": ("align", "captions"), "audio": ("audio",)}


@dataclass(frozen=True)
class Config:
    db_url: str
    db_schema: str
    media_roots: tuple[str, ...]
    cache_dir: str
    work_dir: str
    worker_class: str
    http_port: int
    heartbeat_s: float
    stale_s: float
    reap_interval_s: float
    max_attempts: int
    queue_limit: int
    pod_name: str
    pq_dir: str = DEFAULT_PQ_DIR
    cache_managed: bool = True             # cycle 24: catalog + leader cleaner (index/, audio/, align/)
    cache_defaults: dict | None = None     # MB_CACHE_SETTINGS (JSON): defaults until an admin saves settings
    evidence_dir: str = ""                 # 2.3.0: MB_EVIDENCE_DIR, the evidence packages; empty = switched off
    evidence_urls: dict | None = None      # MB_EVIDENCE_URLS (JSON): health, probe, analysis, metrics, alarms, catalog
    evidence_max_bytes: int = 10 << 30     # MB_EVIDENCE_MAX_BYTES: all packages together

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        schema = e.get("MB_DB_SCHEMA", "public")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(f"invalid MB_DB_SCHEMA {schema!r}")
        roots = json.loads(e.get("MB_MEDIA_ROOTS") or json.dumps(DEFAULT_MEDIA_ROOTS))
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
            raise ValueError("MB_MEDIA_ROOTS must be a JSON list of directory paths")
        klass = e.get("MB_CLASS", "media")
        if klass not in CLASS_TASKS:
            raise ValueError(f"invalid MB_CLASS {klass!r} (media or audio)")
        return Config(
            db_url=e.get("MB_DB_URL", ""),
            db_schema=schema,
            media_roots=tuple(roots),
            cache_dir=e.get("MB_CACHE_DIR", "/var/lib/media-batch/cache"),
            work_dir=e.get("MB_WORK_DIR", "/work"),
            worker_class=klass,
            http_port=int(e.get("MB_HTTP_PORT", "8080")),
            heartbeat_s=float(e.get("MB_HEARTBEAT_S", "2")),
            stale_s=float(e.get("MB_STALE_S", "90")),
            reap_interval_s=float(e.get("MB_REAP_INTERVAL_S", "30")),
            max_attempts=int(e.get("MB_MAX_ATTEMPTS", "3")),
            queue_limit=int(e.get("MB_QUEUE_LIMIT", "4")),     # legacy constant (media_jobs.py); changing it breaks parity
            pod_name=e.get("POD_NAME") or socket.gethostname(),
            pq_dir=e.get("MB_PQ_DIR") or DEFAULT_PQ_DIR,
            cache_managed=(e.get("MB_CACHE_MANAGED", "true").strip().lower() in ("1", "true", "yes", "on")),
            cache_defaults=json.loads(e.get("MB_CACHE_SETTINGS") or "{}"),
            evidence_dir=e.get("MB_EVIDENCE_DIR", ""),
            evidence_urls=json.loads(e.get("MB_EVIDENCE_URLS") or "{}"),
            evidence_max_bytes=int(e.get("MB_EVIDENCE_MAX_BYTES") or 10 << 30),
        )

    def require_db(self) -> None:
        if not self.db_url:
            raise SystemExit("MB_DB_URL is not set")

    @property
    def tasks(self) -> tuple[str, ...]:
        return CLASS_TASKS[self.worker_class]

    @property
    def cache_path(self) -> Path:
        return Path(self.cache_dir)
