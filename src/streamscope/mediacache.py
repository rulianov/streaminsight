"""Monolith side of media-cache management (cycle 24, docs/cycle24-media-cache-cleaning.md).

* Settings: config.json key `cache` (validated by cachectl.validate_settings, edited from Admin > Maintenance, applied
  by the running cleaner on its next cycle, no restart). `cache_key_threads` (restart-only) fixes the thread count in
  cache keys.
* The cleaner thread (cachectl.Cleaner) over the SQLite catalog cache/.catalog.sqlite.
* Admin API (app.py): GET /api/cache, POST /api/cache/plan, POST /api/cache/clean, PUT /api/cache/settings,
  POST /api/cache/pins, GET /api/cache/results, POST /api/cache/results/clean (typed DELETE).
* Results (`pq-jobs/`, `media-jobs/`) are never cleaned automatically; the results API only removes results whose
  source files are all gone, through PqJobs.delete / MediaJobs.forget.
* Events: CACHE_EMERGENCY (warning), CACHE_EMERGENCY_CLEAR, CACHE_EMERGENCY_STUCK go to the event log (source "disk",
  routable to notifications); every eviction is in the catalog's event table and the structured log.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import cachectl

MANUAL_LOCK = threading.Lock()


class MediaCache:
    def __init__(self, manager: Any, pq: Any = None, jobs: Any = None) -> None:
        self.manager = manager
        self.cache_dir = Path(manager.cache_dir)
        self.pq, self.jobs = pq, jobs
        self.catalog = cachectl.catalog_for(self.cache_dir)
        self.enabled = isinstance(self.catalog, cachectl.Catalog)
        self.cleaner = cachectl.Cleaner(self.catalog, self.settings, emit=self._emit, hint=self._hint,
                                        log=self._log) if self.enabled else None
        self._apply()

    # ---------------------------------------------------------------- lifecycle
    def settings(self) -> dict[str, Any]:
        return cachectl.merged_settings(self.manager.settings.get("cache") or {})

    def start(self) -> None:
        if self.cleaner:
            self.cleaner.start()

    def stop(self) -> None:
        if self.cleaner:
            self.cleaner.stop()
        if self.enabled:
            self.catalog.flush()

    def _apply(self) -> None:
        if self.pq is not None:
            self.pq.cache_pin_days = float(self.settings()["pin_days"])

    def _emit(self, severity: str, code: str, message: str) -> None:
        try:
            self.manager.store.event(severity, "disk", code, message)
        except Exception:
            pass
        self._log("cache.event", code=code, message=message)

    def _log(self, event: str, **fields: Any) -> None:
        if self.manager.settings.get("cache_log", True):
            print(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, default=str), flush=True)

    def _hint(self) -> str:
        """Which data holds the space when cleaning cannot reach the floor (from the cycle 19 disk usage scan)."""
        try:
            report = self.manager.health_sampler.storage_report() or {}
        except Exception:
            return ""
        dev = os.stat(self.cache_dir).st_dev
        for fs in report.get("filesystems") or []:
            if fs.get("id") != f"fs:{dev}":
                continue
            rows = [r for r in report.get("categories") or [] if r.get("fs") == fs["id"] and r["key"] != "cache"]
            rows.append({"label": "Data not managed by StreamInsight (backups, OS, other files)",
                         "bytes": fs.get("other_bytes") or 0})
            top = sorted(rows, key=lambda r: -(r.get("bytes") or 0))[:2]
            return "Largest other data on this disk: " + "; ".join(
                f"{r['label']} {r['bytes'] / 1e9:.1f} GB" for r in top if r.get("bytes"))
        return ""

    # ---------------------------------------------------------------- API
    def _need(self) -> cachectl.Cleaner:
        if not self.cleaner:
            raise ValueError("cache management is switched off on this server (CACHECTL=off)")
        return self.cleaner

    def usage(self) -> dict[str, Any]:
        if not self.cleaner:
            return {"available": False, "reason": "cache management is switched off on this server"}
        out = self.cleaner.usage()
        out["results"] = self.results_summary()
        out["key_threads"] = int(self.manager.settings.get("cache_key_threads") or 4)
        out["defaults"] = cachectl.DEFAULT_SETTINGS
        return out

    def plan(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ValueError("send the cleaning options as an object")
        return self._need().make_plan(body)

    def clean(self, body: Any, actor: str = "admin") -> dict[str, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("plan_id"), str):
            raise ValueError("preview first: plan_id is required")
        if not MANUAL_LOCK.acquire(blocking=False):
            raise ValueError("another cache clean is running; wait for it to finish")
        try:
            return self._need().execute(body["plan_id"], actor)
        finally:
            MANUAL_LOCK.release()

    def save_settings(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ValueError("send the cache settings as an object")
        total = cachectl.fs_stats(self.cache_dir)["total"]
        clean = cachectl.validate_settings(body, total)
        with self.manager.lock:
            self.manager.settings["cache"] = clean
            self.manager._write_config()
        self._apply()
        if self.enabled:
            self.catalog.event("settings", "saved", "admin", detail=clean)
        if self.cleaner:
            self.cleaner.signal()
        self._log("cache.settings", settings=clean)
        return {"settings": clean, "resolved": cachectl.resolve(clean, total)}

    def pins(self, body: Any, source: Path | None) -> dict[str, Any]:
        """Pin (or unpin) every cache entry built from one media file: proxy, index, signatures, frames."""
        if not isinstance(body, dict) or type(body.get("pin")) is not bool:
            raise ValueError("pin must be true or false")
        if not self.enabled or source is None:
            raise ValueError("choose a media file")
        keys = self.catalog.keys_for_source(str(source))
        if body["pin"]:
            days = body.get("days")
            if days is not None and (type(days) not in (int, float) or not 0 < days <= 3650):
                raise ValueError("days must be 1 to 3650 (or omitted: until unpinned)")
            until = time.time() + days * 86400 if days else None
            count = self.catalog.pin(keys, until, f"kept for comparisons: {source.name}")
        else:
            count = self.catalog.unpin(keys)
        return {"path": str(source), "pinned": body["pin"], "entries": count, "keys": keys}

    def pin_state(self, source: Path) -> dict[str, Any]:
        if not self.enabled:
            return {"pinned": False, "entries": 0}
        keys = self.catalog.keys_for_source(str(source))
        rows = self.catalog.rows(keys)
        now = time.time()
        pinned = [k for k, r in rows.items() if r.get("pinned_until") and r["pinned_until"] > now]
        return {"path": str(source), "pinned": bool(pinned), "entries": len(keys), "pinned_entries": len(pinned)}

    # ---------------------------------------------------------------- results (never automatic)
    def _results(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.pq is not None:
            for job in self.pq.list():
                sources = [job["reference"]["path"], job["output"]["path"]]
                size = 0
                for suffix in (".meta.json", ".result.json"):
                    try:
                        size += (Path(self.pq.root) / f"{job['id']}{suffix}").stat().st_size
                    except OSError:
                        pass
                out.append({"kind": "pq", "id": job["id"], "label": f"PQ {job['output'].get('name', '')} vs "
                            f"{job['reference'].get('name', '')}", "status": job["status"], "bytes": size,
                            "created": job.get("created"), "sources": sources,
                            "busy": job["status"] in ("queued", "running")})
        if self.jobs is not None:
            root = Path(self.jobs.root)
            for path in sorted(root.glob("*.json")):
                if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                    continue
                key = path.name[:-5]
                try:
                    result = json.loads(path.read_text())
                    st = path.stat()
                except (OSError, ValueError):
                    continue
                size = st.st_size
                art = root / "artifacts" / key
                if art.is_dir():
                    size += sum(f.stat().st_size for f in art.rglob("*") if f.is_file())
                sources = [result[k] for k in ("a", "b") if isinstance(result.get(k), str)]
                kind = "align" if sources else "captions"
                busy = (self.jobs.jobs.get(key) or {}).get("status") in ("queued", "running")
                out.append({"kind": kind, "id": key, "label": "Alignment " + " vs ".join(Path(s).name for s in sources)
                            if sources else "Caption analysis", "status": "complete", "bytes": size,
                            "created": st.st_mtime, "sources": sources, "busy": busy})
        for item in out:
            missing = [s for s in item["sources"] if not os.path.exists(s)]
            item["missing"] = missing
            item["sources_gone"] = bool(item["sources"]) and len(missing) == len(item["sources"])
            item["some_gone"] = bool(missing)
        return out

    def results_summary(self) -> dict[str, Any]:
        items = self._results()
        return {"entries": len(items), "bytes": sum(i["bytes"] for i in items),
                "pq": sum(i["kind"] == "pq" for i in items), "media_jobs": sum(i["kind"] != "pq" for i in items),
                "sources_gone": sum(i["sources_gone"] for i in items),
                "sources_gone_bytes": sum(i["bytes"] for i in items if i["sources_gone"])}

    def results(self, any_missing: bool = False) -> dict[str, Any]:
        items = self._results()
        eligible = [i for i in items if (i["some_gone"] if any_missing else i["sources_gone"]) and not i["busy"]]
        return {"items": sorted(items, key=lambda i: (not i["sources_gone"], -(i["created"] or 0))),
                "eligible": [i["kind"] + ":" + i["id"] for i in eligible],
                "eligible_bytes": sum(i["bytes"] for i in eligible), "any_missing": any_missing}

    def clean_results(self, body: Any, actor: str = "admin") -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("confirmation") != "DELETE":
            raise ValueError("type DELETE to confirm removing results")
        wanted = body.get("ids")
        if not isinstance(wanted, list) or not wanted or not all(isinstance(x, str) for x in wanted):
            raise ValueError("choose the results to remove")
        any_missing = body.get("any_missing", False) is True
        current = {i["kind"] + ":" + i["id"]: i for i in self._results()}
        removed, skipped, freed = [], [], 0
        for ref in wanted:
            item = current.get(ref)
            ok_sources = item and (item["some_gone"] if any_missing else item["sources_gone"])
            if not item or not ok_sources or item["busy"]:
                skipped.append({"id": ref, "reason": "not found" if not item else "in use" if item["busy"]
                                else "its source files exist"})
                continue
            try:
                if item["kind"] == "pq":
                    self.pq.delete(item["id"])
                elif not self.jobs.forget(item["id"]):
                    skipped.append({"id": ref, "reason": "in use"})
                    continue
            except ValueError as exc:
                skipped.append({"id": ref, "reason": str(exc)})
                continue
            removed.append(ref)
            freed += item["bytes"]
        if self.enabled:
            self.catalog.event("results", f"removed {len(removed)} results of deleted files", actor, "results",
                               size=freed, detail={"removed": removed[:200]})
        self._log("cache.results", actor=actor, removed=len(removed), skipped=len(skipped), freed_bytes=freed)
        return {"removed": len(removed), "freed_bytes": freed, "skipped": skipped}

    # ---------------------------------------------------------------- health
    def health_block(self) -> dict[str, Any] | None:
        if not self.cleaner:
            return None
        try:
            return self.cleaner.metrics()
        except Exception as exc:
            return {"error": str(exc)[:200]}
