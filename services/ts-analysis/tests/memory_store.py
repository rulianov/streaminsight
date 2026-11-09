"""In-memory stand-in for ts_analysis.store.PgStore (same interface and semantics), for tests without PostgreSQL.
test_store_contract.py runs one contract suite against this class AND against the real PgStore."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from ts_analysis.store import REAPED_TEXT


class MemoryStore:
    def __init__(self, id_base: int = 1_000_000) -> None:
        self.rows_: dict[int, dict[str, Any]] = {}
        self.outbox: list[dict[str, Any]] = []
        self.lock = threading.RLock()
        self.next_id = self.id_base = id_base

    def claim_created_ms(self, i: int) -> int:
        return self.rows_[i]["created_ms"]

    def migrate(self) -> int:
        if not self.rows_ and self.next_id < self.id_base:       # as PgStore.migrate: the sequence is never lowered
            self.next_id = self.id_base
        return 1

    def ping(self) -> None:
        return None

    def _insert(self, path: str, ts: float, status: str, **extra: Any) -> int:
        i = self.next_id
        self.next_id += 1
        self.rows_[i] = {"id": i, "ts": ts, "path": path, "status": status, "result": None, "error": None,
                         "progress": None, "worker": None, "heartbeat_at": None, "attempts": 0,
                         "created_ms": int(time.time() * 1000), **extra}
        return i

    def create(self, path: str, ts: float | None = None) -> int:
        with self.lock:
            return self._insert(path, time.time() if ts is None else ts, "queued")

    @staticmethod
    def _exposed(r: dict[str, Any]) -> str:
        return "running" if r["status"] == "queued" else r["status"]

    @staticmethod
    def _progress(r: dict[str, Any]) -> float | None:
        return 0.0 if r["status"] == "queued" else ((r["progress"] or 0.0) if r["status"] == "running" else None)

    def rows(self, since: float | None, limit: int) -> list[dict[str, Any]]:
        with self.lock:
            sel = [r for r in self.rows_.values() if not since or r["ts"] >= since]
            sel.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
            if limit >= 0:
                sel = sel[:limit]
            return [{"id": r["id"], "ts": r["ts"], "path": r["path"], "status": self._exposed(r), "error": r["error"],
                     "progress": self._progress(r)} for r in sel]

    def get(self, analysis_id: int) -> dict[str, Any] | None:
        with self.lock:
            r = self.rows_.get(analysis_id)
            return {"id": r["id"], "ts": r["ts"], "path": r["path"], "status": self._exposed(r), "result": r["result"],
                    "error": r["error"]} if r else None

    def active_count(self) -> int:
        with self.lock:
            return sum(r["status"] in ("queued", "running") for r in self.rows_.values())

    def active(self, status: str | None = None, path: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            return [{"id": r["id"], "path": r["path"], "status": r["status"]} for r in sorted(self.rows_.values(), key=lambda r: r["id"])
                    if r["status"] in ("queued", "running") and (not status or r["status"] == status)
                    and (path is None or r["path"] == path)]

    def delete_one(self, analysis_id: int) -> str:
        with self.lock:
            r = self.rows_.get(analysis_id)
            if r is None:
                return "missing"
            if r["status"] in ("queued", "running"):
                return "active"
            del self.rows_[analysis_id]
            return "deleted"

    def delete_all(self) -> int:
        with self.lock:
            n = len(self.rows_)
            self.rows_.clear()
            self.outbox.clear()
            return n

    def purge_before(self, before_ts: float | None) -> int | None:
        with self.lock:
            if any(r["status"] in ("queued", "running") for r in self.rows_.values()):
                return None
            gone = [i for i, r in self.rows_.items() if before_ts is None or r["ts"] < before_ts]
            for i in gone:
                del self.rows_[i]
            return len(gone)

    def _mine(self, i: int, pod: str) -> dict[str, Any] | None:
        r = self.rows_.get(i)
        return r if r and r["worker"] == pod and r["status"] == "running" else None

    def claim(self, pod: str) -> dict[str, Any] | None:
        with self.lock:
            queued = sorted((r["id"] for r in self.rows_.values() if r["status"] == "queued"))
            if not queued:
                return None
            r = self.rows_[queued[0]]
            r.update(status="running", worker=pod, heartbeat_at=time.time(), attempts=r["attempts"] + 1, progress=0.0)
            return {"id": r["id"], "path": r["path"], "created_ms": r["created_ms"]}

    def heartbeat(self, i: int, pod: str, progress: float) -> bool:
        with self.lock:
            r = self._mine(i, pod)
            if not r:
                return False
            r.update(heartbeat_at=time.time(), progress=float(progress))
            return True

    def _add(self, events: list[tuple[str, str, str]]) -> None:
        for subject, msg_id, payload in events:
            if not any(o["msg_id"] == msg_id for o in self.outbox):
                self.outbox.append({"subject": subject, "msg_id": msg_id, "payload": payload, "attempts": 0})

    def complete(self, i: int, pod: str, result_text: str | None, events: list[tuple[str, str, str]]) -> bool:
        with self.lock:
            r = self._mine(i, pod)
            if not r:
                return False
            r.update(status="complete", result=result_text, error=None, progress=None)
            self._add(events)
            return True

    def fail(self, i: int, pod: str, error: str, events: list[tuple[str, str, str]]) -> bool:
        with self.lock:
            r = self._mine(i, pod)
            if not r:
                return False
            r.update(status="failed", result=None, error=error, progress=None)
            self._add(events)
            return True

    def release(self, i: int, pod: str) -> bool:
        with self.lock:
            r = self._mine(i, pod)
            if not r:
                return False
            r.update(status="queued", progress=0.0, worker=None, heartbeat_at=None, attempts=r["attempts"] - 1)
            return True

    def reap(self, stale_s: float, max_attempts: int, done_events: Callable[..., Any] | None = None):
        with self.lock:
            now, requeued, failed = time.time(), [], []
            for r in list(self.rows_.values()):
                if r["status"] == "running" and r["heartbeat_at"] < now - stale_s:
                    if r["attempts"] < max_attempts:
                        r.update(status="queued", progress=0.0, worker=None, heartbeat_at=None)
                        requeued.append(r["id"])
                    else:
                        r.update(status="failed", result=None, error=REAPED_TEXT, progress=None, worker=None)
                        failed.append(r["id"])
                        self._add(done_events(r["id"], r["path"], REAPED_TEXT) if done_events else [])
            return requeued, failed

    def prune(self, retention_days: float) -> int:
        with self.lock:
            cutoff = time.time() - retention_days * 86400
            old = [i for i, r in self.rows_.items() if r["ts"] < cutoff and r["status"] in ("complete", "failed")]
            for i in old:
                del self.rows_[i]
            return len(old)

    def outbox_count(self) -> int:
        return len(self.outbox)

    def outbox_run(self, publish: Callable[[str, str, str], None], limit: int = 100):
        sent, error = 0, None
        with self.lock:
            for row in list(self.outbox[:limit]):
                try:
                    publish(row["subject"], row["msg_id"], row["payload"])
                except Exception as exc:
                    row["attempts"] += 1
                    error = exc
                    break
                self.outbox.remove(row)
                sent += 1
        return sent, error

    # ---- test hooks
    def age_heartbeat(self, i: int, seconds: float) -> None:
        with self.lock:
            self.rows_[i]["heartbeat_at"] -= seconds

    def attempts(self, i: int) -> int:
        return self.rows_[i]["attempts"]

    def status_of(self, i: int) -> str:
        return self.rows_[i]["status"]

    def set_row(self, i: int, **fields: Any) -> None:
        self.rows_[i].update(fields)

    def seed(self, ts: float, path: str, status: str, result: str | None = None, error: str | None = None,
             progress: float | None = None) -> int:
        with self.lock:
            return self._insert(path, ts, status, result=result, error=error, progress=progress)
