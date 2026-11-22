"""In-memory stand-in for pq_service.store.PgStore (same interface and semantics), for tests without PostgreSQL.
test_store_contract.py runs one contract suite against this class AND against the real PgStore."""
from __future__ import annotations

import copy
import threading
import time
from typing import Any

from pq_service.store import ID_RE, MAX_QUEUED, TRANSIENT_KEYS, QueueFull


class MemoryStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.lock = threading.RLock()

    def migrate(self) -> int:
        return 1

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

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        with self.lock:
            now, requeued, failed = time.time(), [], []
            for job_id, r in self.rows.items():
                if r["status"] == "running" and r["heartbeat_at"] < now - stale_s:
                    if r["attempts"] + 1 < max_attempts:
                        r.update(status="queued", worker=None, heartbeat_at=None, attempts=r["attempts"] + 1)
                        r["doc"].update(status="queued", progress=0.0)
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
            row["doc"].update(status="running", started=time.time(), progress=0.0)
            return copy.deepcopy(row["doc"])

    def heartbeat(self, job_id: str, pod: str, progress: float) -> bool:
        with self.lock:
            row = self.rows.get(job_id)
            if not row or row["worker"] != pod or row["status"] != "running":
                return False
            row["heartbeat_at"] = time.time()
            row["doc"]["progress"] = float(progress)
            return True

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
            row["doc"].update(status="queued", progress=0.0)
            return True

    # test hooks
    def age_heartbeat(self, job_id: str, seconds: float) -> None:
        with self.lock:
            self.rows[job_id]["heartbeat_at"] -= seconds

    def attempts(self, job_id: str) -> int:
        return self.rows[job_id]["attempts"]
