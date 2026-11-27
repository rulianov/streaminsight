"""Cycle 24: the monolith's media-cache API (`/api/cache*`, Admin > Maintenance "Media cache") as an orchestration over the
cache owners (docs/design/cycle24-media-cache-cleaning.md 3.8), like `DELETE /api/database` in maintenance.py.

Owners (config `HS_CACHE_OWNERS`): media-inspector (proxies, indexes, probes; frames per pod), media-batch (indexes,
audio, signatures, alignment results), pq-service (PQ results only, no cache). Each owner keeps its catalog, leases and
cleaner; health-service only fans out:

* GET /api/cache: every owner's GET /v1/cache/usage merged (classes summed; `owners` lists each volume);
* POST /api/cache/plan: POST /v1/cache/plan to every cache owner; the plan id handed out encodes the owners' plan ids
  (stateless: any replica can run the clean);
* POST /api/cache/clean {plan_id}: one manual clean at a time cluster-wide (the clean-database advisory lock) with an
  audit row in maintenance_runs (scope "cache") written BEFORE anything is removed, then POST /v1/cache/clean per owner;
* PUT /api/cache/settings: PUT /v1/cache/settings on every cache owner (each validates against its own volume);
* GET /api/cache/results, POST /api/cache/results/clean (typed DELETE, audited): the owners with results;
* POST /api/cache/pins {path, pin}: POST /v1/cache/pins {source, pin} to every cache owner;
* the `cache` block of /api/health (summary of the last usage, refreshed at most every 60 s).
An owner without the endpoints (older version) is listed as "cache management unavailable".
"""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any, Callable

from . import httpc
from .log import log

DEFAULT_CACHE_OWNERS: list[dict[str, Any]] = [
    {"name": "media-inspector", "url": "http://media-inspector-api.streaminsight-ingest.svc", "cache": True, "results": False},
    {"name": "media-batch", "url": "http://media-batch-api.streaminsight-ingest.svc", "cache": True, "results": True},
    {"name": "pq-service", "url": "http://pq-api.streaminsight-ingest.svc", "cache": False, "results": True},
]
CLASS_ORDER = ("garbage", "legacy", "frames", "proxy", "signature", "probe", "index", "results")
SUM_KEYS = ("bytes", "entries", "leased", "pinned", "orphans", "hits_7d", "misses_7d")


def owners_from_env(text: str | None) -> list[dict[str, Any]]:
    owners = json.loads(text) if text else DEFAULT_CACHE_OWNERS
    if not isinstance(owners, list) or not all(isinstance(o, dict) and o.get("name") and o.get("url") for o in owners):
        raise ValueError("HS_CACHE_OWNERS must be a JSON list of {name, url, cache, results}")
    return [{"cache": True, "results": False, **o} for o in owners]


class CacheOrchestrator:
    def __init__(self, owners: list[dict[str, Any]], store: Any, timeout_s: float = 30.0, clean_timeout_s: float = 600.0,
                 call: Callable[..., tuple[int, dict[str, str], bytes]] = httpc.request, clock: Callable[[], float] = time.time) -> None:
        self.owners, self.store, self.timeout_s, self.clean_timeout_s = owners, store, timeout_s, clean_timeout_s
        self.call, self.clock = call, clock
        self.lock = threading.Lock()
        self._summary: tuple[float, dict[str, Any] | None] = (0.0, None)

    # ------------------------------------------------------------------ plumbing
    def _ask(self, owner: dict[str, Any], method: str, path: str, body: Any = None, timeout: float | None = None) -> tuple[int, Any]:
        try:
            status, _, payload = self.call(method, owner["url"], path, json.dumps(body).encode() if body is not None else None,
                                           timeout or self.timeout_s)
        except httpc.Unavailable as exc:
            return 0, {"error": f"{owner['name']} is unavailable ({exc})"}
        try:
            doc = json.loads(payload or b"{}")
        except ValueError:
            doc = {"error": f"{owner['name']} answered {status}"}
        return status, doc

    def _cache_owners(self) -> list[dict[str, Any]]:
        return [o for o in self.owners if o.get("cache")]

    # ------------------------------------------------------------------ usage
    def usage(self) -> dict[str, Any]:
        per: list[dict[str, Any]] = []
        merged: dict[str, dict[str, Any]] = {}
        best: dict[str, Any] | None = None
        events: list[dict[str, Any]] = []
        for owner in self._cache_owners():
            status, doc = self._ask(owner, "GET", "/v1/cache/usage")
            if status != 200 or not doc.get("available"):
                per.append({"name": owner["name"], "available": False,
                            "reason": doc.get("error") or "cache management unavailable (older version)"})
                continue
            per.append({"name": owner["name"], "available": True, "fs": doc["fs"], "state": doc["state"], "mode": doc["mode"],
                        "managed_bytes": doc["managed_bytes"], "reclaimable_bytes": doc["reclaimable_bytes"],
                        "last_run": doc.get("last_run"), "root": doc.get("root")})
            for row in doc["classes"]:
                cur = merged.setdefault(row["class"], {**row, **{k: 0 for k in SUM_KEYS}, "budget": None, "owners": []})
                for key in SUM_KEYS:
                    cur[key] += int(row.get(key) or 0)
                if row.get("entries"):
                    cur["owners"].append(owner["name"])
                if row.get("oldest_access") and (cur.get("oldest_access") is None or row["oldest_access"] < cur["oldest_access"]):
                    cur["oldest_access"] = row["oldest_access"]
                if row.get("budget") is not None:
                    cur["budget"] = (cur["budget"] or 0) + int(row["budget"])
                cur["auto"] = cur.get("auto") or row.get("auto")
                cur["managed"] = cur.get("managed") or row.get("managed")
            events += [{**e, "owner": owner["name"]} for e in doc.get("events") or []]
            if best is None or doc["managed_bytes"] > best["managed_bytes"]:
                best = doc
        if best is None:
            return {"available": False, "reason": "no cache owner answered", "owners": per}
        classes = []
        for name in CLASS_ORDER:
            if name in merged:
                row = merged[name]
                row["reuse_7d"] = round(row["hits_7d"] / row["entries"], 2) if row["entries"] else None
                classes.append(row)
        avail = [p for p in per if p["available"]]
        states = [p["state"] for p in avail]
        out = {**best, "classes": classes, "owners": per, "events": sorted(events, key=lambda e: -(e.get("ts") or 0))[:50],
               "managed_bytes": sum(p["managed_bytes"] for p in avail), "reclaimable_bytes": sum(p["reclaimable_bytes"] for p in avail),
               "state": "emergency" if "emergency" in states else "high" if "high" in states else "normal"}
        out["results"] = self._results_summary()
        out["results_bytes"] = out["results"]["bytes"]
        self._summary = (self.clock(), out)
        return out

    def health_block(self) -> dict[str, Any] | None:
        at, doc = self._summary
        if doc is None or self.clock() - at > 60:
            try:
                doc = self.usage()
            except Exception as exc:                   # noqa: BLE001 - /api/health must not fail because of an owner
                return {"error": str(exc)[:200]}
        if not doc.get("available"):
            return {"pending": True, "owners": doc.get("owners")}
        return {"mode": doc["mode"], "state": doc["state"], "free_bytes": doc["fs"]["free"], "managed_bytes": doc["managed_bytes"],
                "reclaimable_bytes": doc["reclaimable_bytes"], "results_bytes": doc.get("results_bytes", 0),
                "bytes": {c["class"]: c["bytes"] for c in doc["classes"]}, "owners": [p["name"] for p in doc["owners"] if p["available"]]}

    # ------------------------------------------------------------------ plan / clean
    def plan(self, body: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(body, dict):
            return 400, {"error": "send the cleaning options as an object"}
        ids: dict[str, str] = {}
        merged: dict[str, Any] = {"remove": [], "skipped": [], "by_class": {}, "bytes": 0, "remove_count": 0, "skipped_count": 0,
                                  "rebuild": {}, "free_bytes": 0, "free_after": 0, "state": "normal"}
        errors = []
        for owner in self._cache_owners():
            status, doc = self._ask(owner, "POST", "/v1/cache/plan", body, self.clean_timeout_s)
            if status != 200:
                errors.append(f"{owner['name']}: {doc.get('error') or status}")
                continue
            ids[owner["name"]] = doc["id"]
            for key in ("remove", "skipped"):
                merged[key] += [{**c, "owner": owner["name"]} for c in doc[key]]
            for key in ("bytes", "remove_count", "skipped_count"):
                merged[key] += doc[key]
            for cls, v in doc["by_class"].items():
                cur = merged["by_class"].setdefault(cls, {"entries": 0, "bytes": 0})
                cur["entries"] += v["entries"]
                cur["bytes"] += v["bytes"]
            merged["rebuild"].update(doc.get("rebuild") or {})
            if doc["free_bytes"] > merged["free_bytes"]:
                merged.update(free_bytes=doc["free_bytes"], free_after=doc["free_after"], total_bytes=doc.get("total_bytes"))
        if not ids:
            return 502, {"error": "; ".join(errors) or "no cache owner answered"}
        merged["id"] = "hs-" + base64.urlsafe_b64encode(json.dumps(ids, sort_keys=True).encode()).decode().rstrip("=")
        merged["options"] = body
        merged["owners_failed"] = errors
        return 200, merged

    def clean(self, body: Any, actor: str = "admin") -> tuple[int, dict[str, Any]]:
        plan_id = body.get("plan_id") if isinstance(body, dict) else None
        if not isinstance(plan_id, str) or not plan_id.startswith("hs-"):
            return 400, {"error": "preview first: plan_id is required"}
        try:
            text = plan_id[3:]
            ids = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        except ValueError:
            return 400, {"error": "this preview expired or was already used; preview again"}
        by_name = {o["name"]: o for o in self._cache_owners()}
        with self.store.maintenance() as m:                 # one manual clean at a time, audited first
            run_id = m.start("cache", {"plan": ids})
            owners_out, removed, freed, skipped, status = [], 0, 0, [], 200
            for name, owner_plan in ids.items():
                owner = by_name.get(name)
                if owner is None:
                    continue
                st, doc = self._ask(owner, "POST", "/v1/cache/clean", {"plan_id": owner_plan, "actor": actor}, self.clean_timeout_s)
                owners_out.append({"name": name, "status": st, "removed": doc.get("removed", 0), "freed_bytes": doc.get("freed_bytes", 0)})
                if st != 200:
                    status = 502 if st == 0 else st
                    skipped.append({"key": "", "cls": "", "reason": f"{name}: {doc.get('error') or st}"})
                    continue
                removed += doc["removed"]
                freed += doc["freed_bytes"]
                skipped += [{**s, "owner": name} for s in doc.get("skipped") or []]
            result = {"removed": removed, "freed_bytes": freed, "skipped": skipped[:500], "skipped_count": len(skipped)}
            m.finish(run_id, status, result, owners_out)
        log("cache.clean", run_id=run_id, removed=removed, freed_bytes=freed, owners=[(o["name"], o["status"]) for o in owners_out])
        self._summary = (0.0, None)
        return status, {**result, "run_id": run_id}

    def settings(self, body: Any) -> tuple[int, dict[str, Any]]:
        answers, first = [], None
        for owner in self._cache_owners():
            st, doc = self._ask(owner, "PUT", "/v1/cache/settings", body)
            answers.append({"name": owner["name"], "status": st, "error": doc.get("error")})
            if st == 400:
                return 400, {"error": f"{owner['name']}: {doc.get('error')}"}
            if st == 200 and first is None:
                first = doc
        if first is None:
            return 502, {"error": "no cache owner accepted the settings", "owners": answers}
        self._summary = (0.0, None)
        return 200, {**first, "owners": answers}

    def pins(self, body: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(body, dict) or type(body.get("pin")) is not bool or not isinstance(body.get("path"), str):
            return 400, {"error": "send {path, pin}"}
        total = 0
        for owner in self._cache_owners():
            st, doc = self._ask(owner, "POST", "/v1/cache/pins", {"source": body["path"], "pin": body["pin"],
                                                                 "days": body.get("days"), "reason": "kept for comparisons"})
            if st == 200:
                total += int(doc.get("entries") or 0)
        return 200, {"path": body["path"], "pinned": body["pin"], "entries": total}

    # ------------------------------------------------------------------ results
    def _results_items(self, any_missing: bool = False) -> list[dict[str, Any]]:
        items = []
        for owner in self.owners:
            if not owner.get("results"):
                continue
            st, doc = self._ask(owner, "GET", "/v1/cache/results")
            if st != 200:
                continue
            for item in doc.get("items") or []:
                items.append({**item, "owner": owner["name"], "ref": f"{owner['name']}|{item['kind']}:{item['id']}"})
        return items

    def _results_summary(self) -> dict[str, Any]:
        items = self._results_items()
        return {"entries": len(items), "bytes": sum(i.get("bytes") or 0 for i in items), "pq": sum(i["kind"] == "pq" for i in items),
                "media_jobs": sum(i["kind"] != "pq" for i in items), "sources_gone": sum(bool(i.get("sources_gone")) for i in items),
                "sources_gone_bytes": sum(i.get("bytes") or 0 for i in items if i.get("sources_gone"))}

    def results(self, any_missing: bool) -> dict[str, Any]:
        items = self._results_items()
        eligible = [i for i in items if (i.get("some_gone") if any_missing else i.get("sources_gone")) and not i.get("busy")]
        for i in items:
            i.setdefault("label", ("PQ " if i["kind"] == "pq" else "Alignment " if i["kind"] == "align" else "Captions ") + i["id"][:12])
        # the UI joins kind + ":" + id: kind carries the owner, so the joined value is the ref clean_results routes by
        return {"items": [{**i, "kind": f"{i['owner']}|{i['kind']}"} for i in items],
                "eligible": [i["ref"] for i in eligible], "eligible_bytes": sum(i.get("bytes") or 0 for i in eligible),
                "any_missing": any_missing}

    def clean_results(self, body: Any, actor: str = "admin") -> tuple[int, dict[str, Any]]:
        if not isinstance(body, dict) or body.get("confirmation") != "DELETE":
            return 400, {"error": "type DELETE to confirm removing results"}
        refs = body.get("ids")
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and "|" in r for r in refs):
            return 400, {"error": "choose the results to remove"}
        by_owner: dict[str, list[str]] = {}
        for ref in refs:
            name, item = ref.split("|", 1)
            by_owner.setdefault(name, []).append(item)
        owners = {o["name"]: o for o in self.owners if o.get("results")}
        with self.store.maintenance() as m:
            run_id = m.start("cache-results", {"ids": refs, "any_missing": body.get("any_missing") is True})
            removed, freed, skipped, out = 0, 0, [], []
            for name, ids in by_owner.items():
                owner = owners.get(name)
                if owner is None:
                    skipped += [{"id": f"{name}|{i}", "reason": "unknown owner"} for i in ids]
                    continue
                st, doc = self._ask(owner, "POST", "/v1/cache/results/clean", {"ids": ids, "confirmation": "DELETE", "actor": actor,
                                                                               "any_missing": body.get("any_missing") is True})
                out.append({"name": name, "status": st, "removed": doc.get("removed", 0)})
                if st != 200:
                    skipped += [{"id": f"{name}|{i}", "reason": doc.get("error") or str(st)} for i in ids]
                    continue
                removed += doc["removed"]
                freed += doc["freed_bytes"]
                skipped += doc.get("skipped") or []
            result = {"removed": removed, "freed_bytes": freed, "skipped": skipped}
            m.finish(run_id, 200, result, out)
        return 200, {**result, "run_id": run_id}
