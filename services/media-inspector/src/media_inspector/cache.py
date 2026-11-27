"""Cycle 24: media-inspector owns the shared cache classes index/, hdr/ (probe) and proxy/ on its RWX PVC, and each pod
its frames emptyDir (docs/design/cycle24-media-cache-cleaning.md 3.8).

* Catalog and leases: PostgreSQL, tables cache_* in MI_DB_SCHEMA (created by `migrate`); the frames of a pod in a
  SQLite catalog on the pod's emptyDir (local disk, never NFS).
* Cleaners: one leader-elected cleaner for the shared classes (pg_try_advisory_lock; every API replica runs the loop,
  one acts), and a local frames cleaner per pod whose budget stays below the emptyDir sizeLimit (MI_FRAMES_SIZE_LIMIT
  x 0.66), so the kubelet never evicts the pod.
* Owner API v1: GET /v1/cache/usage, POST /v1/cache/plan|clean|pins|leases, GET/PUT /v1/cache/settings.
* Proxy workers (KEDA jobs) get the same environment, so ProxyManager._build takes its build lease in PostgreSQL.

Needs a baseline with streamscope.cachectl (cycle 24); with an older one the API answers 501 "cache management
unavailable" and nothing else changes.
"""
from __future__ import annotations

import os
from typing import Any

from .config import Config
from .log import log

try:  # baseline >= cycle 24
    from streamscope import cachectl
except ImportError:  # pragma: no cover - older baseline
    cachectl = None  # type: ignore[assignment]

SHARED_CLASSES = ("proxy", "index", "probe")
FRAMES_SHARE = 0.66


def frames_budget(cfg: Config) -> int:
    return int(min(2 << 30, cfg.frames_size_limit * FRAMES_SHARE))


def worker_env(cfg: Config) -> None:
    """Proxy workers: the catalog of the shared volume is the API's PostgreSQL schema (no cleaner here)."""
    if cachectl is None or not cfg.cache_managed or not cfg.db_url:
        return
    os.environ.update({"CACHECTL_BACKEND": "postgresql", "CACHECTL_DB_URL": cfg.db_url,
                       "CACHECTL_DB_SCHEMA": cfg.db_schema})


def migrate(cfg: Config) -> None:
    """Create the cache_* tables in the owner's schema (idempotent, expand-only)."""
    if cachectl is None:
        return
    cachectl.PgBackend.from_url(cfg.db_url, cfg.db_schema).ensure()


def start_owner(cfg: Config) -> Any:
    if cachectl is None or not cfg.cache_managed:
        log("cache.unmanaged", reason="baseline without cachectl" if cachectl is None else "MI_CACHE_MANAGED=false")
        return None
    try:
        owner = cachectl.ContainerOwner(
            cfg.cache_path, cfg.db_url, cfg.db_schema, SHARED_CLASSES, pod=cfg.pod_name, local_frames=True,
            frames_budget=frames_budget(cfg), defaults=cfg.cache_defaults,
            log=lambda event, **fields: log(event, **fields))
    except Exception as exc:  # the API serves frames and proxies without cache management rather than not at all
        log("cache.owner.error", level="error", error=str(exc)[:300])
        return None
    owner.start()
    log("cache.owner", classes=list(SHARED_CLASSES), frames_budget=frames_budget(cfg), pod=cfg.pod_name)
    return owner


def handle(owner: Any, method: str, path: str, body: Any) -> tuple[int, Any]:
    if owner is None:
        return 501, {"error": "cache management unavailable on this media-inspector"}
    return owner.handle(method, path, body)
