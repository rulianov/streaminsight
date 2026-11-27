"""Cycle 24: media-batch owns index/, audio/ (probe class) and align/ (signatures) on its PVC, plus the results in
media-jobs/ (never cleaned automatically) (docs/design/cycle24-media-cache-cleaning.md 3.8).

* Catalog and leases in the media-batch schema (tables cache_*, created by `migrate`); one leader-elected cleaner in
  the API deployment; alignment job pods lease the indexes/signatures they read (streamscope.worker job scope).
* Owner API v1 (GET /v1/cache/usage, POST /v1/cache/plan|clean|pins|leases, GET/PUT /v1/cache/settings) plus
  GET /v1/cache/results and POST /v1/cache/results/clean {ids, confirmation: "DELETE"} for alignment results whose
  source files are all gone (caption results carry no source path and are never offered).

Needs a baseline with streamscope.cachectl (cycle 24); otherwise the API answers 501 and nothing else changes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .config import Config
from .log import log

try:  # baseline >= cycle 24
    from streamscope import cachectl
except ImportError:  # pragma: no cover
    cachectl = None  # type: ignore[assignment]

CLASSES = ("index", "probe", "signature")


def job_spec(task: str, key: str) -> dict[str, Any] | None:
    """The `cache_job` run_job parameter: the job leases what it reads (never part of the job identity)."""
    if cachectl is None or task == "audio":
        return None
    return {"holder": f"{task}:{key[:8]}", "pin_days": 0}


def worker_env(cfg: Config) -> None:
    if cachectl is None or not cfg.cache_managed or not cfg.db_url:
        return
    os.environ.update({"CACHECTL_BACKEND": "postgresql", "CACHECTL_DB_URL": cfg.db_url,
                       "CACHECTL_DB_SCHEMA": cfg.db_schema})


def migrate(cfg: Config) -> None:
    if cachectl is not None:
        cachectl.PgBackend.from_url(cfg.db_url, cfg.db_schema).ensure()


def start_owner(cfg: Config) -> Any:
    if cachectl is None or not cfg.cache_managed:
        log("cache.unmanaged", reason="baseline without cachectl" if cachectl is None else "MB_CACHE_MANAGED=false")
        return None
    try:
        owner = cachectl.ContainerOwner(cfg.cache_path, cfg.db_url, cfg.db_schema, CLASSES, pod=cfg.pod_name,
                                        defaults=cfg.cache_defaults, log=lambda event, **f: log(event, **f))
    except Exception as exc:
        log("cache.owner.error", level="error", error=str(exc)[:300])
        return None
    owner.start()
    log("cache.owner", classes=list(CLASSES), pod=cfg.pod_name)
    return owner


def _results(root: Path, active: set[str]) -> list[dict[str, Any]]:
    out = []
    for path in sorted((root / "media-jobs").glob("*.json")):
        if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
            continue
        key = path.name[:-5]
        try:
            result = json.loads(path.read_text())
            size = path.stat().st_size
        except (OSError, ValueError):
            continue
        art = root / "media-jobs" / "artifacts" / key
        if art.is_dir():
            size += sum(f.stat().st_size for f in art.rglob("*") if f.is_file())
        sources = [result[k] for k in ("a", "b") if isinstance(result.get(k), str)]
        missing = [s for s in sources if not os.path.exists(s)]
        out.append({"kind": "align" if sources else "captions", "id": key, "bytes": size, "sources": sources,
                    "missing": missing, "sources_gone": bool(sources) and len(missing) == len(sources),
                    "some_gone": bool(missing), "busy": key in active})
    return out


def handle(owner: Any, cfg: Config, store: Any, method: str, path: str, body: Any) -> tuple[int, Any]:
    if owner is None:
        return 501, {"error": "cache management unavailable on this media-batch"}
    if path == "/v1/cache/results" and method == "GET":
        items = _results(cfg.cache_path, _active(store))
        return 200, {"items": items, "eligible": [f"{i['kind']}:{i['id']}" for i in items
                                                  if i["sources_gone"] and not i["busy"]]}
    if path == "/v1/cache/results/clean" and method == "POST":
        if not isinstance(body, dict) or body.get("confirmation") != "DELETE":
            return 400, {"error": "type DELETE to confirm removing results"}
        wanted = body.get("ids") if isinstance(body.get("ids"), list) else []
        any_missing = body.get("any_missing") is True
        current = {f"{i['kind']}:{i['id']}": i for i in _results(cfg.cache_path, _active(store))}
        removed, skipped, freed = [], [], 0
        for ref in wanted:
            item = current.get(ref)
            if not item or item["busy"] or not (item["some_gone"] if any_missing else item["sources_gone"]):
                skipped.append({"id": ref, "reason": "not found" if not item else "in use" if item["busy"]
                                else "its source files exist"})
                continue
            (cfg.cache_path / "media-jobs" / f"{item['id']}.json").unlink(missing_ok=True)
            shutil.rmtree(cfg.cache_path / "media-jobs" / "artifacts" / item["id"], ignore_errors=True)
            removed.append(ref)
            freed += item["bytes"]
        owner.catalog.event("results", f"removed {len(removed)} results of deleted files",
                            str(body.get("actor") or "health-service")[:80], "results", size=freed)
        return 200, {"removed": len(removed), "freed_bytes": freed, "skipped": skipped}
    return owner.handle(method, path, body)


def _active(store: Any) -> set[str]:
    try:
        return set(store.active_keys())
    except Exception:
        return set()
