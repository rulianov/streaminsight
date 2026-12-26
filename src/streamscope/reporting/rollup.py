"""Monolith rollup of the 1 s samples into report aggregates (cycle 22 W1, design 4.2).

One daemon thread (`Rollup`), started by `MonitorManager`:

* **live**: every `interval_s` (60 s), each input's completed quarter hours up to `now - lag_s` are classified with
  `state.classify` and written (`ReportStore.write_window`) together with the input's cursor (`rpt_meta live:<id>`), so a
  window is written exactly once and a restart resumes where it stopped. The not yet rolled tail (at most 15 min + lag) is
  computed on the fly by the report (`Rollup.tail`).
* **backfill**: at the first start the per-second rows already on disk (lab: about 33 days) are rolled up from the
  deployment quarter hour (`backfill_until`) backwards, newest first, one input-hour per step with a pause between steps,
  at low priority, cursor per input in `rpt_meta bf:<id>` (resumable). Reports for not yet covered periods say so.
* **sources**: the configured inputs are compared with the last `rpt_source_history` row per input; changes are appended.
* **retention** (hourly): report aggregates older than `report_retention_days` (400) and runs/files older than
  `report_file_days` (90); and the hourly batched prune of the old raw tables (`Store.prune_batched`, finding F1 / answer
  22.6), which waits until the backfill is done so it never deletes rows the backfill still needs.

Scans use the read-only connection pool (`Store._reading()`); only the short upserts take `Store.lock`.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from typing import Any, Callable

from . import ses
from . import state as st
from .store import ReportStore

LOG = logging.getLogger("streamscope.reporting")

COLUMNS = ",".join(st.ROW_COLUMNS)
REASON_CODES = {"INPUT_FAILED": "input failed", "INPUT_RECONNECT": "SRT/RIST reconnecting",
                "RECEIVER_RESTART": "receiver restarted"}


def lower_priority() -> None:
    """Nice the calling thread only (Linux: a thread is its own scheduling entity). Elsewhere nothing: `os.nice` would
    lower the whole process."""
    if sys.platform.startswith("linux"):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (OSError, AttributeError):
            pass


def data_streams(db: Any) -> list[str]:
    """Distinct input ids of `metrics`, by skipping through the (stream_id, ts) index instead of scanning 35 M rows."""
    rows = db.execute(
        "WITH RECURSIVE s(id) AS (SELECT MIN(stream_id) FROM metrics UNION ALL "
        "SELECT (SELECT MIN(stream_id) FROM metrics WHERE stream_id > s.id) FROM s WHERE s.id IS NOT NULL) "
        "SELECT id FROM s WHERE id IS NOT NULL").fetchall()
    return [r[0] for r in rows]


def ses_window(db: Any, stream_id: str, start: int, end: float) -> tuple[list[list[Any]], dict[int, float]]:
    """`ses.classify` of one window from `metrics`. `ses_flags` is written by the 2.2.0 receiver; a database without
    the column gives flags derived from the counters."""
    present = any(r[1] == "ses_flags" for r in db.execute("PRAGMA table_info(metrics)"))
    columns = ",".join(c if c != "ses_flags" or present else "NULL" for c in ses.COLUMNS)
    prev = db.execute(f"SELECT {columns} FROM metrics WHERE stream_id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                      (stream_id, start)).fetchone()
    rows = db.execute(f"SELECT {columns} FROM metrics WHERE stream_id=? AND ts>? AND ts<=? ORDER BY ts",
                      (stream_id, start, end + st.GAP_S + 1)).fetchall()
    return ses.classify(rows, start, end, prev)


def compute_window(db: Any, stream_id: str, start: int, end: int, enabled_now: bool
                   ) -> tuple[st.Window, list[tuple[int, str, str, int, int]]]:
    """Classify the window [start, end) of one input from the raw tables (read connection). Returns the window (intervals
    with a reason on no-signal ones, buckets including SRT/RIST and alarm counters) and the per-code counts."""
    prev = db.execute(f"SELECT {COLUMNS} FROM metrics WHERE stream_id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                      (stream_id, start)).fetchone()
    horizon = end + st.GAP_S + 1
    rows = db.execute(f"SELECT {COLUMNS} FROM metrics WHERE stream_id=? AND ts>? AND ts<=? ORDER BY ts",
                      (stream_id, start, horizon)).fetchall()
    later = bool(rows and rows[-1][0] > end) or db.execute(
        "SELECT 1 FROM metrics WHERE stream_id=? AND ts>? LIMIT 1", (stream_id, horizon)).fetchone() is not None
    window = st.classify(rows, start, end, prev, trailing_unknown=later or enabled_now)
    buckets = window.buckets
    codes: list[tuple[int, str, str, int, int]] = []
    for b, code, priority, n in db.execute(
            "SELECT CAST(ts/? AS INTEGER)*? AS b, code, priority, COUNT(*) FROM alarms WHERE stream_id=? AND ts>=? AND ts<? "
            "GROUP BY b, code, priority", (st.BUCKET_S, st.BUCKET_S, stream_id, start, end)):
        codes.append((b, "alarm", code, priority, n))
        row = buckets.setdefault(b, st._new_bucket())
        key = f"alarms_p{priority}" if priority in (1, 2, 3) else None
        if key:
            row[key] = row.get(key, 0) + n
    for b, command, n in db.execute(
            "SELECT CAST(ts/? AS INTEGER)*? AS b, command, COUNT(*) FROM scte35 WHERE stream_id=? AND ts>=? AND ts<? "
            "GROUP BY b, command", (st.BUCKET_S, st.BUCKET_S, stream_id, start, end)):
        codes.append((b, "scte35", command, 0, n))
        row = buckets.setdefault(b, st._new_bucket())
        row["scte35_n"] = row.get("scte35_n", 0) + n
    for r in db.execute(
            "SELECT CAST(ts/? AS INTEGER)*? AS b, SUM(samples), SUM(packets_unique), SUM(packets_lost), SUM(packets_dropped), "
            "SUM(packets_retransmitted), SUM(packets_belated), SUM(rtt_sum), SUM(rtt_n), MIN(rtt_min), MAX(rtt_max) "
            "FROM srt_metrics WHERE stream_id=? AND ts>=? AND ts<? GROUP BY b",
            (st.BUCKET_S, st.BUCKET_S, stream_id, start, end)):
        row = buckets.setdefault(r[0], st._new_bucket())
        row.update(srt_n=r[1] or 0, srt_unique=r[2] or 0, srt_lost=r[3] or 0, srt_dropped=r[4] or 0, srt_retx=r[5] or 0,
                   srt_belated=r[6] or 0, rtt_sum=r[7] or 0.0, rtt_n=r[8] or 0, rtt_min=r[9], rtt_max=r[10])
    # reason of each no-signal interval that starts in this window: the input-state alarm raised around its start
    starts = [iv for iv in window.intervals if iv[2] == st.NO_SIGNAL and iv[0] > start - 1e-6]
    if starts:
        alarms = db.execute(f"SELECT ts, code, message FROM alarms WHERE stream_id=? AND ts>=? AND ts<? AND code IN "
                            f"({','.join('?' * len(REASON_CODES))}) ORDER BY ts",
                            (stream_id, start - 30, end + 15, *REASON_CODES)).fetchall()
        for iv in starts:
            near = [a for a in alarms if iv[0] - 15 <= a[0] <= iv[0] + 15]
            failed = next((a for a in near if a[1] == "INPUT_FAILED"), None)
            pick = failed or (near[0] if near else None)
            if pick is None:
                reason = "no packets"
            elif pick[1] == "INPUT_FAILED":
                reason = f"input failed: {str(pick[2])[:80]}"
            else:
                reason = REASON_CODES[pick[1]]
            iv.append(reason)
    for iv in window.intervals:
        if len(iv) < 4:
            iv.append("")
    window.ses, err_only = ses_window(db, stream_id, start, end)      # availability method 2 (2.2.0)
    for b, row in buckets.items():
        row["err_only_s"] = err_only.get(b, 0.0)
    return window, codes


class Rollup(threading.Thread):
    def __init__(self, store: Any, configured: Callable[[], list[dict[str, Any]]], *,
                 settings: Callable[[], dict[str, Any]] | None = None, interval_s: float = 60.0, lag_s: float = 90.0,
                 step_pause_s: float = 0.05, backfill_step_s: int = 3600, clock: Callable[[], float] = time.time,
                 on_prune: Callable[[float], None] | None = None) -> None:
        super().__init__(name="report-rollup", daemon=True)
        self.store = store
        self.rs = ReportStore(store)
        self.configured = configured
        self.settings = settings or (lambda: {})
        self.interval_s = interval_s
        self.lag_s = lag_s
        self.step_pause_s = step_pause_s
        self.backfill_step_s = backfill_step_s
        self.clock = clock
        self.on_prune = on_prune
        self.stop_event = threading.Event()
        self.lock = threading.Lock()  # one window computation at a time (rollup thread vs. a manual `run_once`)
        self._streams: list[str] = []
        self._streams_at = 0.0
        self.last_live = 0.0
        self.last_prune = 0.0
        self.last_error = ""
        self.backfill: dict[str, Any] = {"done": False, "pct": 0.0, "rows": 0, "seconds": 0.0, "rate": 0.0}

    # ------------------------------------------------------------------ thread
    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        lower_priority()
        while not self.stop_event.is_set():
            now = self.clock()
            try:
                if now - self.last_live >= self.interval_s:
                    self.last_live = now
                    self.sync_sources(now)
                    self.live(now)
                if now - self.last_prune >= 3600:
                    self.last_prune = now
                    self.prune(now)
                if not self.backfill["done"] and self.backfill_once(now):
                    self.stop_event.wait(self.step_pause_s)
                    continue
                if self.ses_backfill_once(now):
                    self.stop_event.wait(self.step_pause_s)
                    continue
            except Exception as exc:  # noqa: BLE001 - the rollup must survive a bad row or a locked database
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.exception("report rollup failed")
                self.stop_event.wait(5)
            self.stop_event.wait(max(0.5, self.interval_s - (self.clock() - self.last_live)))

    # ------------------------------------------------------------------ helpers
    def _configured(self) -> dict[str, dict[str, Any]]:
        return {s["id"]: s for s in self.configured()}

    def streams(self, now: float, refresh: bool = False) -> list[str]:
        if refresh or not self._streams or now - self._streams_at > 600:
            with self.store._reading() as db:
                found = data_streams(db)
            self._streams, self._streams_at = sorted(set(found) | set(self._configured())), now
        return self._streams

    def _window(self, stream_id: str, start: int, end: int, enabled_now: bool, cursor: dict[str, Any]) -> int:
        with self.store._reading() as db:
            window, codes = compute_window(db, stream_id, start, end, enabled_now)
        rows = {b: row for b, row in window.buckets.items() if start <= b < end}
        self.rs.write_window(stream_id, start, end, window.intervals, rows, codes, cursor, ses=window.ses)
        return window.rows

    def _t0(self, now: float) -> int:
        value = self.rs.meta("backfill_until")
        if value is None:
            t0 = st.bucket_of(now)
            self.rs.set_meta({"backfill_until": t0})
            return t0
        return int(float(value))

    # ------------------------------------------------------------------ live
    def live(self, now: float, max_windows: int = 96) -> int:
        """Roll up every input's completed quarter hours (at most `max_windows` per input per call). Returns windows done."""
        with self.lock:
            t0 = self._t0(now)
            cursors = self.rs.meta_prefix("live:")
            configured = self._configured()
            limit = st.bucket_of(now - self.lag_s)
            done = 0
            for sid in self.streams(now):
                cursor = int(float(cursors.get(f"live:{sid}", t0)))
                enabled = bool(configured.get(sid, {}).get("enabled", False))
                n = 0
                while cursor + st.BUCKET_S <= limit and n < max_windows and not self.stop_event.is_set():
                    self._window(sid, cursor, cursor + st.BUCKET_S, enabled, {f"live:{sid}": cursor + st.BUCKET_S})
                    cursor += st.BUCKET_S
                    n += 1
                done += n
            return done

    def live_cursor(self, stream_id: str, now: float) -> int:
        value = self.rs.meta(f"live:{stream_id}")
        return int(float(value)) if value is not None else self._t0(now)

    def tail(self, stream_id: str, start: int, end: float, enabled_now: bool) -> tuple[st.Window, list[tuple]]:
        """The not yet rolled-up window [start, end) computed from raw rows, nothing written (the report's live tail)."""
        with self.store._reading() as db:
            return compute_window(db, stream_id, start, int(end) if end == int(end) else end, enabled_now)

    # ------------------------------------------------------------------ backfill
    def _backfill_bounds(self, now: float) -> tuple[int, dict[str, int], dict[str, int]]:
        t0 = self._t0(now)
        meta = self.rs.meta_prefix("bf")
        if "bf_init" not in meta:
            lows: dict[str, int] = {}
            with self.store._reading() as db:
                for sid in data_streams(db):
                    first = db.execute("SELECT MIN(ts) FROM metrics WHERE stream_id=?", (sid,)).fetchone()[0]
                    if first is not None and first < t0:
                        lows[sid] = st.bucket_of(first)
            values: dict[str, Any] = {f"bf_lo:{sid}": lo for sid, lo in lows.items()}
            values.update({f"bf:{sid}": t0 for sid in lows})
            values["bf_init"] = now
            self.rs.set_meta(values)
            meta = self.rs.meta_prefix("bf")
        lows = {k[6:]: int(float(v)) for k, v in meta.items() if k.startswith("bf_lo:")}
        curs = {k[3:]: int(float(v)) for k, v in meta.items() if k.startswith("bf:")}
        return t0, lows, curs

    def backfill_once(self, now: float) -> bool:
        """One input-hour of backfill (newest first across inputs). False when there is nothing left."""
        with self.lock:
            t0, lows, curs = self._backfill_bounds(now)
            pending = [(cur, sid) for sid, cur in curs.items() if cur > lows.get(sid, cur)]
            total = sum(t0 - lo for lo in lows.values()) or 1
            covered = sum(t0 - curs.get(sid, t0) for sid in lows)
            if not pending:
                self.backfill.update(done=True, pct=100.0)
                if self.rs.meta("bf_done") is None:
                    self.rs.set_meta({"bf_done": now})
                return False
            cur, sid = max(pending)
            lo = max(lows[sid], cur - self.backfill_step_s)
            lo = st.bucket_of(lo)
            enabled = bool(self._configured().get(sid, {}).get("enabled", False))
            started = time.perf_counter()
            rows = self._window(sid, lo, cur, enabled, {f"bf:{sid}": lo})
            elapsed = time.perf_counter() - started
            b = self.backfill
            b["rows"] += rows
            b["seconds"] += elapsed
            b["rate"] = b["rows"] / b["seconds"] if b["seconds"] else 0.0
            b["pct"] = round(100.0 * (covered + cur - lo) / total, 1)
            return True

    def ses_backfill_once(self, now: float) -> bool:
        """Method 2 for 15-minute rows written without it (before 2.2.0, or by 2.1.0 after a rollback) whose raw samples
        are still there: one input-hour, newest first. Only `err_only_s` and `rpt_ses` are written; the rows left to do
        are the ones with `err_only_s` NULL, so it resumes by itself. False when there is nothing left."""
        with self.lock:
            found = []
            streams = self.streams(now)
            with self.store._reading() as db:
                for sid in streams:
                    first = db.execute("SELECT MIN(ts) FROM metrics WHERE stream_id=?", (sid,)).fetchone()[0]
                    if first is None:
                        continue
                    floor = st.bucket_of(first + st.BUCKET_S - 1e-6)     # a partly pruned quarter hour stays as it is
                    top = db.execute("SELECT MAX(bucket) FROM rpt_15m WHERE stream_id=? AND bucket>=? AND "
                                     "err_only_s IS NULL", (sid, floor)).fetchone()[0]
                    if top is not None:
                        found.append((top, sid, floor))
            if not found:
                return False
            top, sid, floor = max(found)
            start, end = max(floor, top + st.BUCKET_S - self.backfill_step_s), top + st.BUCKET_S
            with self.store._reading() as db:
                pieces, err_only = ses_window(db, sid, start, end)
            self.rs.write_ses(sid, start, end, pieces, err_only)
            return True

    def backfill_state(self, now: float) -> dict[str, Any]:
        t0, lows, curs = self._backfill_bounds(now)
        total = sum(t0 - lo for lo in lows.values())
        covered = sum(t0 - curs.get(sid, t0) for sid in lows)
        done = covered >= total
        oldest = min([curs.get(sid, t0) for sid in lows] or [t0])
        return {"done": done, "pct": 100.0 if not total else round(100.0 * covered / total, 1), "until": t0,
                "covered_from": oldest, "rows": self.backfill["rows"], "rate_rows_s": round(self.backfill["rate"])}

    # ------------------------------------------------------------------ sources
    def sync_sources(self, now: float) -> int:
        configured = self._configured()
        latest = self.rs.latest_history()
        rows = []
        for sid, item in configured.items():
            name = str(item.get("name") or sid)
            enabled = bool(item.get("enabled", True))
            protocol = str(item.get("url") or "").split(":", 1)[0].lower()
            last = latest.get(sid)
            if last is None or last["name"] != name or bool(last["enabled"]) != enabled or last["removed"]:
                rows.append((now, sid, name, enabled, False, protocol))
        for sid, last in latest.items():
            if sid not in configured and not last["removed"]:
                rows.append((now, sid, last["name"], False, True, last.get("protocol") or ""))
        self.rs.append_history(rows)
        return len(rows)

    # ------------------------------------------------------------------ retention
    def prune(self, now: float) -> dict[str, Any]:
        settings = self.settings()
        days = int(settings.get("report_retention_days", 400) or 400)
        file_days = int(settings.get("report_file_days", 90) or 90)
        run_cutoff = now - file_days * 86400
        result: dict[str, Any] = {}
        if self.on_prune:
            try:
                self.on_prune(run_cutoff)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("report file prune failed: %s", exc)
        result["reports"] = self.rs.prune(now - days * 86400, run_cutoff)
        state = self.backfill_state(now)
        if state["done"] and hasattr(self.store, "prune_batched"):
            result["raw"] = self.store.prune_batched(self.streams(now, refresh=True), now=now)
        else:
            result["raw"] = "deferred until the report backfill is done"
        return result
