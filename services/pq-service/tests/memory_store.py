"""In-memory stand-in for pq_service.store.PgStore (same interface and semantics), for tests without PostgreSQL.
test_store_contract.py runs one contract suite against this class AND against the real PgStore."""
from __future__ import annotations

import copy
import threading
import time
from typing import Any

from pq_service.store import HISTORY_FETCH, ID_RE, LIVE_KEYS, MAX_QUEUED, SCHEMA_VERSION, TRANSIENT_KEYS, QueueFull


class MemoryStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.lock = threading.RLock()
        self.tpl: dict[str, dict[str, Any]] = {}
        self.reports: dict[str, dict[str, Any]] = {}
        self.pruned_at = 0.0
        self.moved: dict[str, list[Any]] = {}

    def migrate(self) -> int:
        return SCHEMA_VERSION

    def ping(self) -> None:
        return None

    @staticmethod
    def _clean(doc: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy({k: v for k, v in doc.items() if k not in TRANSIENT_KEYS})

    def active_statuses(self) -> dict[str, dict[str, str]]:
        with self.lock:
            return {i: {"status": r["status"]} for i, r in self.rows.items() if r["status"] in ("queued", "running")}

    def insert_jobs(self, docs: list[dict[str, Any]], max_queued: int = MAX_QUEUED) -> None:
        with self.lock:
            active = sum(r["status"] in ("queued", "running") for r in self.rows.values())
            if active + len(docs) > max_queued:
                raise QueueFull()
            for doc in docs:
                assert ID_RE.fullmatch(doc["id"]) and doc["id"] not in self.rows
                self.rows[doc["id"]] = {"status": doc["status"], "created": doc["created"], "doc": self._clean(doc),
                                        "worker": None, "heartbeat_at": None, "attempts": 0}

    def list_docs(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = sorted(self.rows.items(), key=lambda kv: (kv[1]["created"], kv[0]), reverse=True)
            return [copy.deepcopy(r["doc"]) for _, r in rows]

    def get_doc(self, job_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.rows.get(job_id)
            return copy.deepcopy(row["doc"]) if row else None

    def delete(self, job_id: str) -> str | None:
        with self.lock:
            row = self.rows.pop(job_id, None)
            return row["status"] if row else None

    def batch_name(self, batch: str) -> str | None:
        with self.lock:
            rows = sorted((r["created"], r["doc"].get("batch_name") or "") for r in self.rows.values()
                          if r["doc"].get("batch") == batch)
            return rows[0][1] if rows else None

    def batch_ids(self, batch: str) -> list[str]:
        with self.lock:
            return sorted(i for i, r in self.rows.items() if r["doc"].get("batch") == batch)

    def rename_batch(self, batch: str, name: str) -> list[str]:
        with self.lock:
            ids = self.batch_ids(batch)
            for i in ids:
                self.rows[i]["doc"]["batch_name"] = name
            return ids

    def active_using(self, paths: list[str]) -> list[str]:
        with self.lock:
            return sorted(i for i, r in self.rows.items() if r["status"] in ("queued", "running")
                          and (r["doc"]["reference"]["path"] in paths or r["doc"]["output"]["path"] in paths))

    def running_using(self, paths: list[str]) -> list[str]:
        with self.lock:
            return sorted(i for i, r in self.rows.items() if r["status"] == "running"
                          and (r["doc"]["reference"]["path"] in paths or r["doc"]["output"]["path"] in paths))

    def relocate_jobs(self, old: str, new: str, name: str, moved_at: float) -> dict[str, list[str]]:
        from pq_service.store import MOVED_KEEP
        with self.lock:
            changed: dict[str, list[str]] = {}
            for side in ("reference", "output"):
                for job_id in sorted(self.rows):
                    doc = self.rows[job_id]["doc"]
                    if doc[side]["path"] == old:
                        doc[side] = {**doc[side], "path": new, "name": name}
                        changed.setdefault(job_id, []).append(side)
            for value in self.moved.values():
                if value[0] == old:
                    value[0] = new
            self.moved[old] = [new, moved_at]
            for key in sorted(self.moved, key=lambda k: self.moved[k][1])[: max(0, len(self.moved) - MOVED_KEEP)]:
                del self.moved[key]
            return changed

    def moved_to(self, old: str) -> str | None:
        with self.lock:
            entry = self.moved.get(old)
            return entry[0] if entry else None

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        with self.lock:
            now, requeued, failed = time.time(), [], []
            for job_id, r in self.rows.items():
                if r["status"] == "running" and r["heartbeat_at"] < now - stale_s:
                    if r["attempts"] + 1 < max_attempts:
                        r.update(status="queued", worker=None, heartbeat_at=None, attempts=r["attempts"] + 1)
                        r["doc"].update(status="queued", progress=0.0)
                        for key in LIVE_KEYS + ("attempt",):
                            r["doc"].pop(key, None)
                        requeued.append(job_id)
                    else:
                        r.update(status="failed", worker=None, attempts=r["attempts"] + 1)
                        r["doc"].update(status="failed", finished=now,
                                        error=f"the comparison worker stopped unexpectedly {r['attempts']} times")
                        failed.append(job_id)
            return requeued, failed

    def claim(self, pod: str) -> dict[str, Any] | None:
        with self.lock:
            queued = sorted((r["created"], i) for i, r in self.rows.items() if r["status"] == "queued")
            if not queued:
                return None
            row = self.rows[queued[0][1]]
            row.update(status="running", worker=pod, heartbeat_at=time.time())
            for key in LIVE_KEYS:
                row["doc"].pop(key, None)
            row["doc"].update(status="running", started=time.time(), progress=0.0, attempt=row["attempts"] + 1)
            return copy.deepcopy(row["doc"])

    def heartbeat(self, job_id: str, pod: str, progress: float, live: dict[str, Any] | None = None) -> bool:
        with self.lock:
            row = self.rows.get(job_id)
            if not row or row["worker"] != pod or row["status"] != "running":
                return False
            row["heartbeat_at"] = time.time()
            row["doc"]["progress"] = float(progress)
            row["doc"].update({k: v for k, v in (live or {}).items() if k in LIVE_KEYS and v is not None})
            return True

    def history(self, model: str, extended: bool, limit: int = HISTORY_FETCH) -> list[dict[str, Any]]:
        with self.lock:
            rows = [r["doc"] for r in self.rows.values() if r["status"] == "complete" and r["doc"].get("model") == model
                    and r["doc"].get("extended") is bool(extended) and isinstance(r["doc"].get("timings"), dict)]
            rows.sort(key=lambda d: (d.get("finished") or 0, d["id"]), reverse=True)
            return [copy.deepcopy({"status": d["status"], "finished": d.get("finished"), "created": d.get("created"),
                                   "timings": d["timings"]}) for d in rows[:limit]]

    def save_from_worker(self, job: dict[str, Any], pod: str) -> bool:
        with self.lock:
            row = self.rows.get(job["id"])
            if not row or row["worker"] != pod:
                return False
            doc = self._clean(job)
            if "batch_name" in row["doc"]:   # a rename while the job ran survives the final save
                doc["batch_name"] = row["doc"]["batch_name"]
            row.update(status=doc["status"], doc=doc)
            if doc["status"] == "queued":
                row.update(worker=None, heartbeat_at=None)
            return True

    def release(self, job_id: str, pod: str) -> bool:
        with self.lock:
            row = self.rows.get(job_id)
            if not row or row["worker"] != pod or row["status"] != "running":
                return False
            row.update(status="queued", worker=None, heartbeat_at=None)
            for key in LIVE_KEYS + ("attempt",):
                row["doc"].pop(key, None)
            row["doc"].update(status="queued", progress=0.0)
            return True

    # ------------------------------------------------------------------ reports (cycle 20 W6)
    def templates(self) -> list[dict[str, Any]]:
        with self.lock:
            return [copy.deepcopy(t) for t in sorted(self.tpl.values(), key=lambda t: (t["name"].lower(), t["id"]))]

    def save_template(self, item: dict[str, Any], max_templates: int, insert: bool) -> str | None:
        with self.lock:
            if any(t["name"].lower() == item["name"].lower() and t["id"] != item["id"] for t in self.tpl.values()):
                return "exists"
            if insert:
                if len(self.tpl) >= max_templates:
                    return "full"
            elif item["id"] not in self.tpl:
                return "missing"
            self.tpl[item["id"]] = copy.deepcopy(item)
            return None

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        with self.lock:
            return copy.deepcopy(self.tpl.get(template_id))

    def delete_template(self, template_id: str) -> bool:
        with self.lock:
            return self.tpl.pop(template_id, None) is not None

    def insert_report(self, doc: dict[str, Any], max_active: int) -> bool:
        with self.lock:
            if sum(r["status"] in ("queued", "running") for r in self.reports.values()) >= max_active:
                return False
            assert ID_RE.fullmatch(doc["id"]) and doc["id"] not in self.reports
            self.reports[doc["id"]] = {"status": doc["status"], "created": doc["created"], "doc": self._clean(doc),
                                       "worker": None, "heartbeat_at": None, "attempts": 0}
            return True

    def list_reports(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = sorted(self.reports.items(), key=lambda kv: (kv[1]["created"], kv[0]), reverse=True)
            return [copy.deepcopy(r["doc"]) for _, r in rows]

    def get_report(self, report_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.reports.get(report_id)
            return copy.deepcopy(row["doc"]) if row else None

    def set_report_pinned(self, report_id: str, pinned: bool) -> dict[str, Any] | None:
        with self.lock:
            row = self.reports.get(report_id)
            if not row:
                return None
            row["doc"]["pinned"] = pinned
            return copy.deepcopy(row["doc"])

    def delete_report(self, report_id: str) -> str | None:
        with self.lock:
            row = self.reports.pop(report_id, None)
            return row["status"] if row else None

    def claim_report(self, pod: str) -> dict[str, Any] | None:
        with self.lock:
            queued = sorted((r["created"], i) for i, r in self.reports.items() if r["status"] == "queued")
            if not queued:
                return None
            row = self.reports[queued[0][1]]
            row.update(status="running", worker=pod, heartbeat_at=time.time())
            row["doc"].update(status="running", started=time.time(), progress=0.0, phase="")
            return copy.deepcopy(row["doc"])

    def heartbeat_report(self, report_id: str, pod: str, progress: float, phase: str) -> bool:
        with self.lock:
            row = self.reports.get(report_id)
            if not row or row["worker"] != pod or row["status"] != "running":
                return False
            row["heartbeat_at"] = time.time()
            row["doc"].update(progress=float(progress), phase=phase)
            return True

    def save_report_from_worker(self, doc: dict[str, Any], pod: str) -> bool:
        with self.lock:
            row = self.reports.get(doc["id"])
            if not row or row["worker"] != pod:
                return False
            new = self._clean(doc)
            new["pinned"] = row["doc"].get("pinned", False)
            row.update(status=new["status"], doc=new)
            return True

    def reap_reports(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        with self.lock:
            now, requeued, failed = time.time(), [], []
            for report_id, r in self.reports.items():
                if r["status"] == "running" and r["heartbeat_at"] < now - stale_s:
                    if r["attempts"] + 1 < max_attempts:
                        r.update(status="queued", worker=None, heartbeat_at=None, attempts=r["attempts"] + 1)
                        r["doc"].update(status="queued", progress=0.0)
                        requeued.append(report_id)
                    else:
                        r.update(status="failed", worker=None, attempts=r["attempts"] + 1)
                        r["doc"].update(status="failed", finished=now,
                                        error=f"the report worker stopped unexpectedly {r['attempts']} times")
                        failed.append(report_id)
            return requeued, failed

    def last_pruned(self) -> float:
        return self.pruned_at

    def mark_pruned(self, when: float) -> None:
        self.pruned_at = when

    # test hooks
    def age_heartbeat(self, job_id: str, seconds: float) -> None:
        with self.lock:
            (self.rows.get(job_id) or self.reports[job_id])["heartbeat_at"] -= seconds

    def attempts(self, job_id: str) -> int:
        return self.rows[job_id]["attempts"]
