"""Cycle 24: pq-service and the media cache (docs/design/cycle24-media-cache-cleaning.md 3.8).

* Signature cache (PQ_SIG_CACHE_DIR). A comparison job leases the signatures it reads and pins them for
  PQ_CACHE_PIN_DAYS when it completes (streamscope.worker job scope, `cache_job` parameter of PqJobs._run):
  - PQ_CACHE_OWNER_URL set (the directory is on another owner's volume, e.g. media-batch's PVC): leases go through the
    owner's API (`POST /v1/cache/leases`, cachectl.RemoteCatalog); the owner's cleaner honours them;
  - the directory is read-only (default: the legacy cache mounted read-only): no catalog (CACHECTL=off), reads only;
  - otherwise (per-pod work dir): a local SQLite catalog in the pod, gone with the pod.
  pq-service runs no cleaner: it owns no shared cache volume.
* Results: PQ comparisons are results, never cleaned automatically. GET /v1/cache/results lists them with their
  source files; POST /v1/cache/results/clean {ids, confirmation: "DELETE"} removes those whose files are all gone
  (health-service calls it for Admin > Maintenance).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import Config
from .log import log


def worker_env(cfg: Config) -> None:
    sig = Path(cfg.sig_cache_dir) if cfg.sig_cache_dir else None
    if cfg.cache_owner_url:
        os.environ.update({"CACHECTL_BACKEND": "remote", "CACHECTL_OWNER_URL": cfg.cache_owner_url})
        mode = "remote"
    elif sig is not None and not os.access(sig, os.W_OK):
        os.environ["CACHECTL"] = "off"
        mode = "read-only"
    else:
        mode = "local"
    log("cache.worker", mode=mode, sig_cache_dir=str(sig or ""))


def _results(catalog: Any, results_dir: Path) -> list[dict[str, Any]]:
    out = []
    for job in catalog.list():
        sources = [job["reference"]["path"], job["output"]["path"]]
        missing = [s for s in sources if not os.path.exists(s)]
        try:
            size = (results_dir / f"{job['id']}.result.json").stat().st_size
        except OSError:
            size = 0
        out.append({"kind": "pq", "id": job["id"], "label": f"PQ {job['output'].get('name', '')} vs "
                    f"{job['reference'].get('name', '')}", "status": job["status"], "bytes": size,
                    "created": job.get("created"), "sources": sources, "missing": missing,
                    "sources_gone": len(missing) == len(sources), "some_gone": bool(missing),
                    "busy": job["status"] in ("queued", "running")})
    return out


def handle(catalog: Any, cfg: Config, method: str, path: str, body: Any) -> tuple[int, Any]:
    results_dir = Path(cfg.results_dir)
    if method == "GET" and path == "/v1/cache/results":
        items = _results(catalog, results_dir)
        return 200, {"items": items, "eligible": [f"pq:{i['id']}" for i in items if i["sources_gone"] and not i["busy"]]}
    if method == "POST" and path == "/v1/cache/results/clean":
        if not isinstance(body, dict) or body.get("confirmation") != "DELETE":
            return 400, {"error": "type DELETE to confirm removing results"}
        any_missing = body.get("any_missing") is True
        current = {f"pq:{i['id']}": i for i in _results(catalog, results_dir)}
        removed, skipped, freed = [], [], 0
        for ref in body.get("ids") if isinstance(body.get("ids"), list) else []:
            item = current.get(ref)
            if not item or item["busy"] or not (item["some_gone"] if any_missing else item["sources_gone"]):
                skipped.append({"id": ref, "reason": "not found" if not item else "in use" if item["busy"]
                                else "its source files exist"})
                continue
            try:
                catalog.delete(item["id"])
            except ValueError as exc:
                skipped.append({"id": ref, "reason": str(exc)})
                continue
            removed.append(ref)
            freed += item["bytes"]
        log("cache.results", removed=len(removed), skipped=len(skipped), freed_bytes=freed,
            actor=str(body.get("actor") or "health-service")[:80])
        return 200, {"removed": len(removed), "freed_bytes": freed, "skipped": skipped}
    return 404, {"error": "not found"}
