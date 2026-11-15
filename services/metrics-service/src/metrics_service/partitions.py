"""Partition management (design 2.5): create ahead, create on demand inside the retention window, drop expired ones, publish `raw_floor`.

The writer uses `Partitions.available()` before every batch (a row whose partition does not exist and may not be created is rejected and
counted, never a failed transaction); the CronJob `metrics-service-partitions` calls `maintain()`.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

import psycopg

from . import schema as S
from .log import log

MAX_CREATE_PER_CALL = 96


class Partitions:
    def __init__(self, store: Any, raw_retention_hours: int, retention_days: int, ahead_hours: int = 48, ahead_days: int = 7,
                 clock: Callable[[], float] = time.time) -> None:
        self.store, self.clock = store, clock
        self.raw_retention_s = raw_retention_hours * S.HOUR
        self.retention_s = retention_days * S.DAY
        self.ahead = {S.RAW_TABLE: ahead_hours * S.HOUR, S.MINUTE_TABLE: ahead_days * S.DAY, S.PID_TABLE: ahead_days * S.DAY,
                      S.SRT_TABLE: ahead_days * S.DAY}
        self.known: dict[str, set[int]] = {t: set() for t in S.PARTITIONED}
        self.lock = threading.Lock()
        self.ddl_lock = threading.Lock()
        self.refreshed_at = 0.0

    # ------------------------------------------------------------------ catalog
    def refresh(self) -> None:
        sql = ("SELECT p.relname AS parent, c.relname AS child FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
               "JOIN pg_class p ON p.oid = i.inhparent JOIN pg_namespace n ON n.oid = p.relnamespace WHERE n.nspname = %s")
        with self.store._conn() as conn:
            rows = conn.execute(sql, (self.store.schema,)).fetchall()
        known: dict[str, set[int]] = {t: set() for t in S.PARTITIONED}
        for parent, child in rows:
            if parent in known:
                start = S.part_start(parent, child)
                if start is not None:
                    known[parent].add(start)
        with self.lock:
            self.known = known
            self.refreshed_at = self.clock()

    def retention(self, table: str) -> float:
        return self.raw_retention_s if table == S.RAW_TABLE else self.retention_s

    def allowed(self, table: str, start: int, now: float) -> bool:
        """May a partition starting at `start` exist: not wholly older than the retention, not beyond the creation horizon."""
        step = S.PARTITIONED[table]
        return start + step > now - self.retention(table) and start <= now + self.ahead[table]

    def available(self, table: str, timestamps: list[float]) -> set[int]:
        """Starts of the partitions that exist (created on demand where allowed) for the given timestamps. Others are missing."""
        starts = {S.align(table, t) for t in timestamps}
        with self.lock:
            missing = starts - self.known[table]
        if missing:
            self.refresh()
            with self.lock:
                missing = starts - self.known[table]
        if missing:
            now = self.clock()
            creatable = sorted(m for m in missing if self.allowed(table, m, now))[:MAX_CREATE_PER_CALL]
            if creatable:
                self.create(table, creatable)
                with self.lock:
                    missing = starts - self.known[table]
        with self.lock:
            return starts - missing

    def create(self, table: str, starts: list[int]) -> int:
        made = 0
        with self.ddl_lock:                      # the writer's ingest thread and its housekeeping thread both create partitions (1.1.1): never two CREATE TABLE ... PARTITION OF at once
            with self.store._conn() as conn:
                for start in starts:
                    conn.execute(S.create_partition_sql(self.store.schema, table, start))
                    made += 1
        with self.lock:
            self.known[table].update(starts)
        return made

    # ------------------------------------------------------------------ maintenance (CronJob and writer)
    def ensure_ahead(self, back_hours: int = 2) -> int:
        """Current partitions plus the creation horizon (48 h hourly, 7 d daily). `back_hours` also covers late rows of the last hours."""
        now = self.clock()
        made = 0
        self.refresh()
        for table, step in S.PARTITIONED.items():
            lo = S.align(table, now - (back_hours * S.HOUR if table == S.RAW_TABLE else S.DAY))
            hi = S.align(table, now + self.ahead[table])
            want = [s for s in range(lo, hi + step, step) if s not in self.known[table]]
            made += self.create(table, want) if want else 0
        return made

    def drop_expired(self, lock_timeout: str = "5s") -> dict[str, list[str]]:
        now = self.clock()
        dropped: dict[str, list[str]] = {t: [] for t in S.PARTITIONED}
        self.refresh()
        with self.store._conn() as conn:
            conn.execute(f"SET lock_timeout = '{lock_timeout}'")
            for table, step in S.PARTITIONED.items():
                cutoff = now - self.retention(table)
                for start in sorted(self.known[table]):
                    if start + step <= cutoff:
                        name = S.part_name(table, start)
                        try:
                            conn.execute(f'DROP TABLE IF EXISTS "{self.store.schema}"."{name}"')
                            dropped[table].append(name)
                            with self.lock:
                                self.known[table].discard(start)
                        except psycopg.errors.LockNotAvailable:
                            log("partitions.drop_locked", level="warning", partition=name)
                            break
        return dropped

    def publish_floor(self) -> float:
        """raw_floor = lower bound of the oldest raw partition that holds data or may (0 when there is none)."""
        with self.lock:
            starts = sorted(self.known[S.RAW_TABLE])
        floor_ = float(starts[0]) if starts else 0.0
        self.store.set_meta("raw_floor", floor_)
        self.store._floor_cache = (0.0, 0.0)
        return floor_

    def maintain(self) -> dict[str, Any]:
        """The CronJob: create ahead, drop expired, publish raw_floor, report the oldest overdue partition (alert input)."""
        made = self.ensure_ahead(back_hours=1)
        dropped = self.drop_expired()
        floor_ = self.publish_floor()
        overdue = 0
        now = self.clock()
        with self.lock:
            for table, step in S.PARTITIONED.items():
                overdue += sum(1 for s in self.known[table] if s + step <= now - self.retention(table))
        result = {"created": made, "dropped": {t: len(v) for t, v in dropped.items()}, "raw_floor": floor_, "overdue": overdue}
        log("partitions.done", **{k: (json.dumps(v) if isinstance(v, dict) else v) for k, v in result.items()})
        return result
