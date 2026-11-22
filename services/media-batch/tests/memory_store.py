"""In-memory stand-in for media_batch.store.PgStore (same interface and semantics), for tests without PostgreSQL.
test_store_contract.py runs one contract suite against this class AND against the real PgStore."""
from __future__ import annotations

import copy
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from media_batch.store import MEDIA_TASKS, REAPED_TEXT


class MemoryTx:
    def __init__(self, store: "MemoryStore") -> None:
        self.s = store

    def row(self, key: str) -> dict[str, Any] | None:
        r = self.s.rows.get(key)
        return {"task": r["task"], "status": r["status"], "doc": copy.deepcopy(r["doc"])} if r else None

    def active_media(self) -> int:
        return sum(r["task"] in MEDIA_TASKS and r["status"] in ("queued", "running") for r in self.s.rows.values())

    def upsert(self, key: str, task: str, params: dict[str, Any], doc: dict[str, Any]) -> bool:
        old = self.s.rows.get(key)
        if old and old["status"] in ("queued", "running"):
            return False
        self.s.seq += 1
        self.s.rows[key] = {"task": task, "status": "queued", "params": copy.deepcopy(params), "doc": copy.deepcopy(doc),
                            "created": self.s.seq, "worker": None, "heartbeat_at": None, "attempts": 0}
        return True


class MemoryStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.lock = threading.RLock()
        self.seq = 0

    def migrate(self) -> int:
        return 1

    def ping(self) -> None:
        return None

    @contextmanager
    def locked(self, name: str) -> Iterator[MemoryTx]:
        with self.lock:
            yield MemoryTx(self)

    def active_keys(self) -> list[str]:
        with self.lock:
            return [k for k, r in self.rows.items() if r["status"] in ("queued", "running")]

    def get_doc(self, key: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.rows.get(key)
            return copy.deepcopy(r["doc"]) if r else None

    def reap(self, stale_s: float, max_attempts: int) -> tuple[list[str], list[str]]:
        with self.lock:
            now, requeued, failed = time.time(), [], []
            for key, r in self.rows.items():
                if r["status"] == "running" and r["heartbeat_at"] < now - stale_s:
                    if r["attempts"] + 1 < max_attempts:
                        r.update(status="queued", worker=None, heartbeat_at=None, attempts=r["attempts"] + 1)
                        r["doc"].update({"progress": 0.0} if r["task"] == "audio" else {"status": "queued", "progress": 0})
                        requeued.append(key)
                    else:
                        r.update(status="failed", worker=None, attempts=r["attempts"] + 1)
                        r["doc"].update(status="failed", error=REAPED_TEXT.format(n=r["attempts"]))
                        failed.append(key)
            return requeued, failed

    def claim(self, pod: str, tasks: tuple[str, ...]) -> dict[str, Any] | None:
        with self.lock:
            queued = sorted((r["created"], k) for k, r in self.rows.items() if r["status"] == "queued" and r["task"] in tasks)
            if not queued:
                return None
            key = queued[0][1]
            r = self.rows[key]
            r.update(status="running", worker=pod, heartbeat_at=time.time())
            if r["task"] != "audio":
                r["doc"]["status"] = "running"
            return {"key": key, "task": r["task"], "params": copy.deepcopy(r["params"]), "doc": copy.deepcopy(r["doc"])}

    def _mine(self, key: str, pod: str) -> dict[str, Any] | None:
        r = self.rows.get(key)
        return r if r and r["worker"] == pod and r["status"] == "running" else None

    def heartbeat(self, key: str, pod: str, progress: float) -> bool:
        with self.lock:
            r = self._mine(key, pod)
            if not r:
                return False
            r["heartbeat_at"] = time.time()
            r["doc"]["progress"] = float(progress)
            return True

    def complete(self, key: str, pod: str) -> bool:
        with self.lock:
            r = self._mine(key, pod)
            if not r:
                return False
            r.update(status="complete", heartbeat_at=time.time())
            r["doc"].update(status="complete", progress=1.0 if r["task"] == "audio" else 1)
            return True

    def fail(self, key: str, pod: str, error: str) -> bool:
        with self.lock:
            r = self._mine(key, pod)
            if not r:
                return False
            r.update(status="failed", heartbeat_at=time.time())
            r["doc"].update(status="failed", error=error)
            return True

    def release(self, key: str, pod: str) -> bool:
        with self.lock:
            r = self._mine(key, pod)
            if not r:
                return False
            r.update(status="queued", worker=None, heartbeat_at=None)
            r["doc"].update({"progress": 0.0} if r["task"] == "audio" else {"status": "queued", "progress": 0})
            return True

    # test hooks
    def age_heartbeat(self, key: str, seconds: float) -> None:
        with self.lock:
            self.rows[key]["heartbeat_at"] -= seconds

    def attempts(self, key: str) -> int:
        return self.rows[key]["attempts"]

    def status_of(self, key: str) -> str:
        return self.rows[key]["status"]
