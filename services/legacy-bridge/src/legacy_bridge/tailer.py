"""The tail: read legacy-core's SQLite strictly read-only and turn new rows into `raised` messages (design 2.1, 2.2).

Rules (all enforced here and unit tested):
- file:<path>?mode=ro, PRAGMA query_only=1, busy_timeout; never immutable=1, never PRAGMA journal_mode, never a write.
- A fresh connection per pass and one short read transaction, closed before anything is published, so the bridge never holds
  a SHARED lock between passes (legacy's last close can checkpoint, and long readers would starve its checkpoints).
- Tail key is the rowid `id` with a `ts` guard on the cursor row; a missing or different cursor row means legacy deleted the
  tail or reused the id (clean_database, delete_stream_history): rescan the last few seconds by ts (a tail reset).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol
from urllib.parse import quote

from . import envelopes
from .config import Config
from .envelopes import Message
from .log import log
from .metrics import Metrics
from .resync import ResyncQueue, ResyncRequest, mismatched_blocks
from .state import RevisionConflict, State, StateStore
from .tables import TableSpec


class Publisher(Protocol):
    def publish(self, messages: list[Message]) -> None: ...


def connect_ro(path: str, busy_timeout_ms: int = 2000) -> sqlite3.Connection:
    """Read-only connection; autocommit mode so that the explicit BEGIN below is the only transaction."""
    uri = f"file:{quote(path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=busy_timeout_ms / 1000, isolation_level=None, check_same_thread=False)
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute("PRAGMA query_only=1")
    return conn


@dataclass
class PassPlan:
    """What one read transaction decided; nothing here has been published yet."""
    raised: list[tuple] = field(default_factory=list)
    syncs: list[Message] = field(default_factory=list)
    state: State | None = None
    reset: bool = False
    legacy_max_id: int = 0
    read_seconds: float = 0.0
    rows_read: int = 0
    mismatched: int = 0
    request_id: str | None = None


class Tailer:
    """One bridged table. Pure SQLite logic: publishing and state writes live in Bridge."""

    def __init__(self, cfg: Config, spec: TableSpec, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.spec, self.clock = cfg, spec, clock

    # ------------------------------------------------------------------ helpers (inside a read transaction)
    def _max(self, conn: sqlite3.Connection) -> tuple[int, float]:
        row = conn.execute(f"SELECT {self.spec.key}, {self.spec.ts} FROM {self.spec.name} ORDER BY {self.spec.key} DESC LIMIT 1").fetchone()
        return (int(row[0]), float(row[1])) if row else (0, 0.0)

    def initial_state(self, conn: sqlite3.Connection) -> State:
        """First start: no backfill. window_start_ts = now, cursor = the current maximum row."""
        conn.execute("BEGIN")
        try:
            cursor_id, cursor_ts = self._max(conn)
        finally:
            conn.execute("COMMIT")
        return State(self.clock(), cursor_id, cursor_ts)

    def _tail(self, conn: sqlite3.Connection, state: State) -> tuple[list[tuple], bool]:
        spec = self.spec
        reset = False
        if state.cursor_id > 0:
            guard = conn.execute(f"SELECT {spec.ts} FROM {spec.name} WHERE {spec.key}=?", (state.cursor_id,)).fetchone()
            reset = guard is None or float(guard[0]) != state.cursor_ts
        if reset:
            rows = conn.execute(f"SELECT {spec.select} FROM {spec.name} WHERE {spec.ts} >= ? ORDER BY {spec.key}",
                                (state.cursor_ts - self.cfg.tail_reset_margin_s,)).fetchall()
            return rows, True
        rows: list[tuple] = []
        last = state.cursor_id
        while len(rows) < self.cfg.max_rows_per_pass:
            chunk = conn.execute(f"SELECT {spec.select} FROM {spec.name} WHERE {spec.key} > ? ORDER BY {spec.key} LIMIT ?",
                                 (last, self.cfg.batch)).fetchall()
            rows.extend(chunk)
            if len(chunk) < self.cfg.batch:
                break
            last = chunk[-1][0]
        return rows, False

    # ------------------------------------------------------------------ digest and sync blocks
    def digest(self, conn: sqlite3.Connection, floor_ts: float, upto_id: int) -> dict[int, tuple[int, int]]:
        """Same arithmetic as alarm-service: CAST(real AS INTEGER) and PostgreSQL trunc() both truncate toward zero."""
        spec, block = self.spec, self.cfg.block
        rows = conn.execute(
            f"SELECT {spec.key}/{block}, count(*), sum(CAST({spec.ts}*1000000 AS INTEGER)) FROM {spec.name} "
            f"WHERE {spec.ts} >= ? AND {spec.key} <= ? GROUP BY 1", (floor_ts, upto_id)).fetchall()
        return {int(b): (int(c), int(s)) for b, c, s in rows}

    def _block_rows(self, conn: sqlite3.Connection, block: int, floor_ts: float, upto_id: int) -> list[tuple]:
        spec, size = self.spec, self.cfg.block
        return conn.execute(
            f"SELECT {spec.select} FROM {spec.name} WHERE {spec.key} BETWEEN ? AND ? AND {spec.key} <= ? AND {spec.ts} >= ? "
            f"ORDER BY {spec.key}", (block * size, block * size + size - 1, upto_id, floor_ts)).fetchall()

    def _sync_messages(self, conn: sqlite3.Connection, request: ResyncRequest, state: State, producer: str) -> tuple[list[Message], int]:
        floor = max(request.floor_ts, state.window_start_ts)
        local = self.digest(conn, floor, request.upto_id)
        bad = mismatched_blocks(local, request.digest)
        size, now = self.cfg.block, self.clock()
        out: list[Message] = []
        run_start: int | None = None
        run_end = 0

        def flush_empty() -> None:
            nonlocal run_start
            if run_start is not None:
                out.append(self._sync_msg([], request, state, floor, run_start * size, (run_end + 1) * size - 1, producer, now))
                run_start = None

        for b in bad:
            rows = self._block_rows(conn, b, floor, request.upto_id)
            if not rows:
                if run_start is not None and b == run_end + 1:
                    run_end = b
                else:
                    flush_empty()
                    run_start, run_end = b, b
                continue
            flush_empty()
            out.extend(self._split(rows, request, state, floor, b * size, (b + 1) * size - 1, producer, now))
        flush_empty()
        return out, len(bad)

    def _sync_msg(self, rows: list[tuple], request: ResyncRequest, state: State, floor: float, from_id: int, to_id: int,
                  producer: str, now: float) -> Message:
        return envelopes.sync(self.spec, rows, request_id=request.request_id, window_start_ts=state.window_start_ts, floor_ts=floor,
                              upto_id=request.upto_id, from_id=from_id, to_id=to_id, producer=producer, now=now)

    def _split(self, rows: list[tuple], request: ResyncRequest, state: State, floor: float, from_id: int, to_id: int,
               producer: str, now: float) -> list[Message]:
        msg = self._sync_msg(rows, request, state, floor, from_id, to_id, producer, now)
        if len(msg.payload) <= self.cfg.max_sync_bytes or len(rows) < 2:
            return [msg]
        mid = len(rows) // 2
        cut = rows[mid - 1][0]
        return (self._split(rows[:mid], request, state, floor, from_id, cut, producer, now)
                + self._split(rows[mid:], request, state, floor, cut + 1, to_id, producer, now))

    # ------------------------------------------------------------------ one pass
    def read_pass(self, state: State, request: ResyncRequest | None, producer: str) -> PassPlan:
        started = time.monotonic()
        conn = connect_ro(self.cfg.db, self.cfg.busy_timeout_ms)
        plan = PassPlan()
        try:
            conn.execute("BEGIN")
            try:
                rows, reset = self._tail(conn, state)
                plan.raised, plan.reset = rows, reset
                plan.legacy_max_id, max_ts = self._max(conn)
                if request is not None:
                    plan.syncs, plan.mismatched = self._sync_messages(conn, request, state, producer)
                    plan.request_id = request.request_id
            finally:
                conn.execute("COMMIT")
        finally:
            conn.close()
        plan.rows_read = len(rows)
        if reset:
            plan.state = State(state.window_start_ts, plan.legacy_max_id, max_ts)
        elif rows:
            plan.state = State(state.window_start_ts, int(rows[-1][0]), float(rows[-1][1]))
        else:
            plan.state = state
        plan.read_seconds = time.monotonic() - started
        return plan


class Bridge:
    """Pass loop: read (SQLite) -> publish and await every PubAck -> write the cursor (KV, CAS)."""

    def __init__(self, cfg: Config, spec: TableSpec, io: Publisher, states: StateStore, resyncs: ResyncQueue,
                 metrics: Metrics | None = None, clock: Callable[[], float] = time.time,
                 exit_fn: Callable[[int], Any] = os._exit) -> None:
        self.cfg, self.spec, self.io, self.states, self.resyncs = cfg, spec, io, states, resyncs
        self.metrics = metrics or Metrics("bridge_")
        self.clock, self.exit_fn = clock, exit_fn
        self.tailer = Tailer(cfg, spec, clock)
        self.producer = f"legacy-bridge@{cfg.version}"
        self.state: State | None = None
        self.revision = 0
        self.last_pass_at = 0.0           # last pass attempt that made progress (even a failed one): liveness
        self.last_ok_at = 0.0             # last successful pass: readiness
        self.last_error: str | None = None
        self.lock = threading.Lock()
        self.published_total = self.sync_published_total = self.tail_resets_total = 0
        self.legacy_max_id = 0
        self.lag_s = 0.0
        self.last_mismatched = 0
        self.db_down = False
        self.started_at = clock()

    # ------------------------------------------------------------------ state
    def ensure_state(self) -> bool:
        if self.state is not None:
            return True
        loaded = self.states.load()
        if loaded is None:
            conn = connect_ro(self.cfg.db, self.cfg.busy_timeout_ms)
            try:
                initial = self.tailer.initial_state(conn)
            finally:
                conn.close()
            try:
                self.revision = self.states.create(initial)
            except RevisionConflict:
                loaded = self.states.load()      # lost the creation race to another bridge: the CAS update below exits us
            else:
                self.state = initial
                log("bridge.first_start", window_start_ts=initial.window_start_ts, cursor_id=initial.cursor_id)
                return True
        self.state, self.revision = loaded
        log("bridge.resume", window_start_ts=self.state.window_start_ts, cursor_id=self.state.cursor_id)
        return True

    # ------------------------------------------------------------------ one pass
    def run_pass(self) -> int:
        """Returns the number of messages published. Never raises for legacy/NATS trouble (it is recorded and retried)."""
        self.last_pass_at = self.clock()
        try:
            self.ensure_state()
            assert self.state is not None
            request = self.resyncs.take()
            plan = self.tailer.read_pass(self.state, request, self.producer)
        except sqlite3.Error as exc:
            self.db_down = True
            self._fail("legacy.db_unavailable", exc)
            self._stall_lag()
            return 0
        except Exception as exc:                  # KV unreachable (NATS down): retry next pass
            self._fail("bridge.state_unavailable", exc)
            self._stall_lag()
            return 0
        self.db_down = False
        self.metrics.observe("read_txn_seconds", plan.read_seconds)
        if plan.reset:
            self.tail_resets_total += 1
            self.metrics.inc("tail_resets_total")
            log("bridge.tail_reset", level="warning", cursor_id=self.state.cursor_id, new_cursor_id=plan.state.cursor_id)
        now = self.clock()
        in_window = [r for r in plan.raised if float(r[1]) >= self.state.window_start_ts]
        raised = [envelopes.raised(self.spec, r, self.producer, now) for r in in_window]
        bad = sum(1 for r in in_window if self.spec.bad_row is not None and self.spec.bad_row(r))
        messages = raised + plan.syncs
        try:
            if messages:
                self.io.publish(messages)
        except Exception as exc:
            self._fail("bridge.publish_failed", exc)
            self._stall_lag(plan, in_window)
            if request is not None:
                self.resyncs.put(request)       # keep it unless a newer one arrived meanwhile
            return 0
        if self.cfg.test_exit_after_publish and messages:
            log("bridge.test_exit_after_publish", level="warning")
            self.exit_fn(137)                    # fault injection: acks received, cursor not written (design 8.6)
        if plan.state != self.state:
            try:
                self.revision = self.states.update(plan.state, self.revision)
            except RevisionConflict as exc:
                log("bridge.revision_conflict", level="error", error=str(exc))
                self.exit_fn(1)
                raise
            except Exception as exc:
                self._fail("bridge.state_write_failed", exc)
                return len(messages)             # re-published next pass; deduplicated by Nats-Msg-Id and by the upsert
            self.state = plan.state
        self.published_total += len(raised)
        self.sync_published_total += len(plan.syncs)
        self.metrics.inc("published_total", len(raised))
        if bad:
            self.metrics.inc("bad_rows_total", bad)
        self.metrics.inc("sync_published_total", len(plan.syncs))
        if plan.request_id is not None:
            self.last_mismatched = plan.mismatched
            log("bridge.resync_done", request_id=plan.request_id, mismatched_blocks=plan.mismatched, messages=len(plan.syncs))
        self.legacy_max_id = plan.legacy_max_id
        self.lag_s = max(0.0, self.clock() - float(plan.raised[-1][1])) if plan.raised else 0.0
        self.metrics.set("lag_seconds", self.lag_s)
        self.metrics.set("legacy_max_id", plan.legacy_max_id)
        self.metrics.set("cursor_id", self.state.cursor_id)
        self.last_ok_at, self.last_error = self.clock(), None
        return len(messages)

    def _stall_lag(self, plan: PassPlan | None = None, unpublished: list[tuple] | None = None) -> None:
        """Failed pass: lag_s must reflect the backlog instead of the last successful pass (cycle 8 finding F3, it used to stay near 0
        while nothing could be published). With a read plan: the age of the oldest unpublished row, and legacy_max_id / cursor_id are
        refreshed so the backlog is visible. Without one (legacy or the KV unreachable): the time since the last successful pass."""
        now = self.clock()
        if plan is not None:
            self.legacy_max_id = plan.legacy_max_id
            self.metrics.set("legacy_max_id", plan.legacy_max_id)
            if unpublished:
                self.lag_s = max(self.lag_s, now - min(float(r[1]) for r in unpublished))
        else:
            self.lag_s = max(self.lag_s, now - (self.last_ok_at or self.started_at))
        if self.state is not None:
            self.metrics.set("cursor_id", self.state.cursor_id)
        self.metrics.set("lag_seconds", self.lag_s)

    def _fail(self, event: str, exc: BaseException) -> None:
        self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        self.metrics.inc("pass_errors_total")
        log(event, level="warning", error=self.last_error)

    # ------------------------------------------------------------------ loop
    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.run_pass()
            # legacy-core stopped (its last close removes -wal/-shm, so a read-only open fails): retry every 2 s, stay alive
            stop.wait(2.0 if self.db_down else self.cfg.poll_s)

    def status(self) -> dict[str, Any]:
        st = self.state
        return {"window_start_ts": st.window_start_ts if st else None, "cursor_id": st.cursor_id if st else None,
                "cursor_ts": st.cursor_ts if st else None, "legacy_max_id": self.legacy_max_id, "lag_s": round(self.lag_s, 3),
                "last_pass_at": self.last_pass_at or None, "published_total": self.published_total,
                "sync_published_total": self.sync_published_total, "tail_resets_total": self.tail_resets_total,
                "last_error": self.last_error, "version": self.cfg.version}
