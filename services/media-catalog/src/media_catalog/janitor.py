"""Periodic cleanup, one replica per tick (advisory lock). Every step is idempotent and safe to repeat.

  1. receiving rows past `expires` -> terminated, `.part` unlinked
  2. rows stuck in `stored` (crash after the rename) or `receiving` with a complete file and no live lease -> finalise
  3. `.staging/*.part` without a live row and older than 1 h -> deleted
  4. `uploads/.*.part` (legacy single-request leftovers) older than 24 h -> deleted
  5. rows in a final state older than 7 days -> deleted
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from .log import log
from .tus import UUID_RE, TusError, TusService

STUCK_AFTER_S = 30.0
ORPHAN_PART_AGE_S = 3600.0
LEGACY_PART_AGE_S = 24 * 3600.0
ROW_RETENTION_S = 7 * 24 * 3600.0


class Janitor:
    def __init__(self, store: Any, tus: TusService, interval_s: float = 60.0) -> None:
        self.store, self.tus, self.interval_s = store, tus, interval_s
        self.halt = threading.Event()
        self.thread: threading.Thread | None = None

    def run_once(self, now: float | None = None) -> dict[str, int]:
        """One pass (without the advisory lock; `tick` adds it). `now` is for tests (file ages)."""
        now = time.time() if now is None else now
        out = {"expired": 0, "finalised": 0, "orphans": 0, "legacy_parts": 0, "purged": 0}
        for upload_id in self.store.expire_uploads():
            self.tus._unlink_part(upload_id)
            out["expired"] += 1
        for row in self.store.stuck_uploads(STUCK_AFTER_S):
            try:
                if row["status"] == "receiving":
                    try:
                        if self.tus.part_size(row["id"]) != row["length"]:
                            continue
                    except FileNotFoundError:
                        self.store.set_failed(row["id"], "staging file is missing")
                        continue
                self.tus.finalise(row)
                out["finalised"] += 1
            except TusError:
                continue
            except Exception as exc:
                log("janitor.finalise_failed", level="error", id=row["id"], error=str(exc)[:200])
        live = self.store.live_part_ids()
        out["orphans"] = self._sweep(self.tus.cfg.staging_path, now, ORPHAN_PART_AGE_S,
                                     lambda p: p.name.endswith(".part") and UUID_RE.fullmatch(p.name[:-5] or "") is not None
                                     and p.name[:-5] not in live)
        out["legacy_parts"] = self._sweep(self.tus.catalog.upload_dir, now, LEGACY_PART_AGE_S,
                                          lambda p: p.name.startswith(".") and p.name.endswith(".part"))
        out["purged"] = self.store.purge_uploads(ROW_RETENTION_S)
        return out

    @staticmethod
    def _sweep(directory: Path, now: float, age_s: float, match: Any) -> int:
        removed = 0
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return 0
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_file(follow_symlinks=False) and match(path) and now - entry.stat().st_mtime > age_s:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def tick(self) -> dict[str, int] | None:
        with self.store.advisory("media-catalog:janitor") as got:
            return self.run_once() if got else None

    def run(self) -> None:
        while not self.halt.wait(self.interval_s):
            try:
                result = self.tick()
                if result and any(result.values()):
                    log("janitor.done", **result)
            except Exception as exc:
                log("janitor.error", level="error", error=str(exc).strip()[:300])

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, name="janitor", daemon=True)
        self.thread.start()
