"""Report aggregates (cycle 22 W4, design docs/design/cycle22-live-stream-reports.md 4.3 and 5.2): `report_15m` and `report_intervals`
computed from `samples_1s` (+ `srt_1m`) with the vendored monolith `state.py` (report_state.py), and the read side for report-service.

The rollup mirrors the monolith's `streamscope/reporting/rollup.py` (live quarter hours with a per-source cursor written in the same
transaction as the window; a resumable newest-first backfill of the raw rows already stored; retention), with these differences
(docs/design/cycle22-services.md):

* it runs inside the `rollup` CronJob (every 5 min, after the 1-minute rollup, within the job's budget) instead of a thread;
* metrics-service does not know whether a source is enabled, so the time after a source's last sample is always `unknown`
  (`trailing_unknown=True`, the monolith's rule for an enabled input); report-service removes unknown time inside the disabled/removed
  spans of its source history, which gives the monolith's figures;
* alarm and SCTE-35 counts are not here (alarm-service and scte35-service own them), and no outage reason is stored: report-service
  derives it from alarm-service at report time with the monolith's rule (input-state alarm within 15 s of the outage start).

Since 2.2.0 (availability method 2, `streamscope.reporting.ses`): `report_ses` and `report_15m.err_only_s`, computed with every
window; the same for rows written without them while the raw samples exist (`ses_backfill`); and quarter hours that got samples after
they were rolled up (`report_dirty`, filled by the writer) are computed again.

Reads add the not yet rolled tail (from the source's live cursor to the end of the requested range) and, while the backfill runs, a
not yet backfilled part of at most 2 days per source, computed from the raw rows without writing: the monolith `ReportService.load()`.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from streamscope.reporting import channel_history, ses

from . import report_state as st
from .log import log

COLUMNS = ",".join(f"s.{c}" if c != "ts" else "s.ts" for c in st.ROW_COLUMNS)
SRT_FIELDS = ("srt_n", "srt_unique", "srt_lost", "srt_dropped", "srt_retx", "srt_belated", "rtt_sum", "rtt_n", "rtt_min", "rtt_max")
ROW_FIELDS = (*st.BUCKET_FIELDS, *SRT_FIELDS, "err_only_s")
NULLABLE = ("br_min", "br_max", "df_max", "mlr_max", "pcr_oj_max", "rtt_min", "rtt_max", "err_only_s")
SES_COLUMNS = ",".join(f"s.{c}" for c in ses.COLUMNS)
INT_FIELDS = ("br_n", "loss_ts", "cc", "tei", "sync", "socket_drops", "srt_n", "srt_unique", "srt_lost", "srt_dropped", "srt_retx",
              "srt_belated", "rtt_n")
RAW_PENDING_S = 2 * 86400
MAX_RANGE_S = 400 * 86400 + 3 * 86400       # a report covers at most 400 days (plus the DST and bucket rounding margin)
LOCK = "metrics-service:report-rollup"


def _col(name: str) -> str:
    kind = "int8 NOT NULL DEFAULT 0" if name in INT_FIELDS else ("float8" if name in NULLABLE else "float8 NOT NULL DEFAULT 0")
    return f"{name} {kind}"


# Schema step 2 (cycle 22, expand only; metrics-service 1.1.x never reads these tables).
SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS report_15m (
  source_key int NOT NULL, bucket bigint NOT NULL,
  {', '.join(_col(c) for c in ROW_FIELDS)},
  PRIMARY KEY (source_key, bucket)
);
CREATE INDEX IF NOT EXISTS report_15m_bucket ON report_15m (bucket);
CREATE TABLE IF NOT EXISTS report_intervals (
  source_key int NOT NULL, start float8 NOT NULL, "end" float8 NOT NULL, state text NOT NULL, reason text NOT NULL DEFAULT '',
  PRIMARY KEY (source_key, start, state)
);
CREATE INDEX IF NOT EXISTS report_intervals_end ON report_intervals (source_key, "end");
CREATE TABLE IF NOT EXISTS report_meta (key text PRIMARY KEY, value float8 NOT NULL);
INSERT INTO schema_version VALUES (2) ON CONFLICT DO NOTHING;
"""


# Schema step 3 (2.2.0, expand only: nullable columns without a table rewrite; metrics-service 2.1.0 names its columns and ignores these).
# The columns are added only when missing: ALTER TABLE takes an exclusive lock even with IF NOT EXISTS.
def _add_column(table: str, column: str, kind: str) -> str:
    return (f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND "
            f"table_name = '{table}' AND column_name = '{column}') THEN ALTER TABLE {table} ADD COLUMN {column} {kind}; END IF; END $$;")


SCHEMA_SQL_3 = f"""
{_add_column('samples_1s', 'ses_flags', 'int')}
{_add_column('report_15m', 'err_only_s', 'float8')}
CREATE INDEX IF NOT EXISTS report_15m_no_ses ON report_15m (source_key, bucket) WHERE err_only_s IS NULL;
CREATE TABLE IF NOT EXISTS report_ses (
  source_key int NOT NULL, start float8 NOT NULL, "end" float8 NOT NULL, flags int NOT NULL,
  PRIMARY KEY (source_key, start)
);
CREATE INDEX IF NOT EXISTS report_ses_end ON report_ses (source_key, "end");
CREATE TABLE IF NOT EXISTS report_dirty (source_key int NOT NULL, bucket bigint NOT NULL, PRIMARY KEY (source_key, bucket));
INSERT INTO report_meta (key, value) VALUES ('ses_exact_from', extract(epoch FROM clock_timestamp())) ON CONFLICT DO NOTHING;
INSERT INTO schema_version VALUES (3) ON CONFLICT DO NOTHING;
"""


# Schema step 4 (2.8.0, expand only): the SRT/RIST link counters of each second (streamscope.link_loss); 2.7.1 names its
# columns and ignores these.
SCHEMA_SQL_4 = f"""
{_add_column('samples_1s', 'link_lost', 'int')}
{_add_column('samples_1s', 'link_dropped', 'int')}
{_add_column('samples_1s', 'link_rtt_ms', 'real')}
INSERT INTO schema_version VALUES (4) ON CONFLICT DO NOTHING;
"""


# ------------------------------------------------------------------------------------------------ window computation
def ses_window(cur: Any, key: int, start: float, end: float) -> tuple[list[list[Any]], dict[int, float]]:
    """`rollup.ses_window` of the monolith on PostgreSQL."""
    prev = cur.execute(f"SELECT {SES_COLUMNS} FROM samples_1s s WHERE s.source_key = %s AND s.ts <= %s ORDER BY s.ts DESC LIMIT 1",
                       (key, start)).fetchone()
    rows = cur.execute(f"SELECT {SES_COLUMNS} FROM samples_1s s WHERE s.source_key = %s AND s.ts > %s AND s.ts <= %s ORDER BY s.ts",
                       (key, start, end + st.GAP_S + 1)).fetchall()
    return ses.classify([tuple(r) for r in rows], start, end, tuple(prev) if prev else None)


def compute_window(cur: Any, key: int, start: float, end: float) -> st.Window:
    """`streamscope.reporting.rollup.compute_window` on PostgreSQL (samples and SRT/RIST minutes; no alarms, no reasons)."""
    prev = cur.execute(f"SELECT {COLUMNS} FROM samples_1s s WHERE s.source_key = %s AND s.ts <= %s ORDER BY s.ts DESC LIMIT 1",
                       (key, start)).fetchone()
    horizon = end + st.GAP_S + 1
    rows = cur.execute(f"SELECT {COLUMNS} FROM samples_1s s WHERE s.source_key = %s AND s.ts > %s AND s.ts <= %s ORDER BY s.ts",
                       (key, start, horizon)).fetchall()
    window = st.classify([tuple(r) for r in rows], start, end, tuple(prev) if prev else None, trailing_unknown=True)
    buckets = window.buckets
    for r in cur.execute(
            "SELECT (floor(ts / %s) * %s)::bigint AS b, sum(samples), sum(packets_unique), sum(packets_lost), sum(packets_dropped), "
            "sum(packets_retransmitted), sum(packets_belated), sum(rtt_sum), sum(rtt_n), min(rtt_min), max(rtt_max) "
            "FROM srt_1m WHERE source_key = %s AND ts >= %s AND ts < %s GROUP BY 1", (st.BUCKET_S, st.BUCKET_S, key, start, end)).fetchall():
        row = buckets.setdefault(int(r[0]), st._new_bucket())
        row.update(srt_n=int(r[1] or 0), srt_unique=int(r[2] or 0), srt_lost=int(r[3] or 0), srt_dropped=int(r[4] or 0),
                   srt_retx=int(r[5] or 0), srt_belated=int(r[6] or 0), rtt_sum=float(r[7] or 0.0), rtt_n=int(r[8] or 0),
                   rtt_min=r[9], rtt_max=r[10])
    for iv in window.intervals:
        if len(iv) < 4:
            iv.append("")
    window.ses, err_only = ses_window(cur, key, start, end)
    for b, row in buckets.items():
        row["err_only_s"] = err_only.get(b, 0.0)
    return window


def _row_values(row: dict[str, Any]) -> list[Any]:
    return [row.get(f, None if f in NULLABLE else 0) for f in ROW_FIELDS]


def write_window(conn: Any, key: int, start: int, end: int, intervals: list[list[Any]], rows: dict[int, dict[str, Any]],
                 meta: dict[str, float], pieces: list[list[Any]] | None = None) -> None:
    """`ReportStore.write_window` of the monolith: replace the window of one source and merge the touching neighbours, with the cursor,
    in one transaction (the caller's)."""
    conn.execute("DELETE FROM report_15m WHERE source_key = %s AND bucket >= %s AND bucket < %s", (key, start, end))
    conn.execute('DELETE FROM report_intervals WHERE source_key = %s AND start >= %s AND "end" <= %s', (key, start, end))
    if rows:
        cols = ",".join(ROW_FIELDS)
        with conn.cursor() as cur:
            cur.executemany(f"INSERT INTO report_15m (source_key, bucket, {cols}) VALUES (%s, %s, {','.join(['%s'] * len(ROW_FIELDS))})",
                            [(key, b, *_row_values(row)) for b, row in sorted(rows.items())])
    _replace_ses(conn, key, start, end, pieces or [])
    pieces = [list(i) + ([""] if len(i) < 4 else []) for i in intervals]
    if pieces and pieces[0][0] == start:
        row = conn.execute('SELECT start, reason FROM report_intervals WHERE source_key = %s AND "end" = %s AND state = %s',
                           (key, start, pieces[0][2])).fetchone()
        if row:
            conn.execute("DELETE FROM report_intervals WHERE source_key = %s AND start = %s AND state = %s", (key, row[0], pieces[0][2]))
            pieces[0][0], pieces[0][3] = row[0], row[1] or pieces[0][3]
    if pieces and pieces[-1][1] == end:
        row = conn.execute('SELECT "end", reason FROM report_intervals WHERE source_key = %s AND start = %s AND state = %s',
                           (key, end, pieces[-1][2])).fetchone()
        if row:
            conn.execute("DELETE FROM report_intervals WHERE source_key = %s AND start = %s AND state = %s", (key, end, pieces[-1][2]))
            pieces[-1][1], pieces[-1][3] = row[0], pieces[-1][3] or row[1]
    if pieces:
        with conn.cursor() as cur:
            cur.executemany('INSERT INTO report_intervals (source_key, start, "end", state, reason) VALUES (%s, %s, %s, %s, %s) '
                            'ON CONFLICT (source_key, start, state) DO UPDATE SET "end" = excluded."end", reason = excluded.reason',
                            [(key, s, e, state, reason or "") for s, e, state, reason in pieces])
    if meta:
        _set_meta(conn, meta)


def _replace_ses(conn: Any, key: int, start: float, end: float, pieces: list[list[Any]]) -> None:
    conn.execute("DELETE FROM report_ses WHERE source_key = %s AND start >= %s AND start < %s", (key, start, end))
    if pieces:
        with conn.cursor() as cur:
            cur.executemany('INSERT INTO report_ses (source_key, start, "end", flags) VALUES (%s, %s, %s, %s) '
                            'ON CONFLICT (source_key, start) DO UPDATE SET "end" = excluded."end", flags = excluded.flags',
                            [(key, s, e, int(flags)) for s, e, flags in pieces])


def _cut_intervals(conn: Any, key: int, start: float, end: float) -> None:
    """Split stored intervals at the window edges, so that a window can be replaced."""
    for s, e, state, reason in conn.execute('SELECT start, "end", state, reason FROM report_intervals WHERE source_key = %s AND "end" > %s '
                                            "AND start < %s", (key, start, end)).fetchall():
        if s >= start and e <= end:
            continue
        conn.execute("DELETE FROM report_intervals WHERE source_key = %s AND start = %s AND state = %s", (key, s, state))
        for a, b in ((s, min(e, start)), (max(s, start), min(e, end)), (max(s, end), e)):
            if b > a:
                conn.execute('INSERT INTO report_intervals (source_key, start, "end", state, reason) VALUES (%s, %s, %s, %s, %s)',
                             (key, a, b, state, reason))


def _set_meta(conn: Any, values: dict[str, float]) -> None:
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO report_meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                        [(k, float(v)) for k, v in values.items()])


def _meta(conn: Any, prefix: str = "") -> dict[str, float]:
    if prefix:
        rows = conn.execute("SELECT key, value FROM report_meta WHERE key LIKE %s", (prefix.replace("_", r"\_") + "%",)).fetchall()
    else:
        rows = conn.execute("SELECT key, value FROM report_meta").fetchall()
    return {r[0]: float(r[1]) for r in rows}


def _sources(conn: Any) -> dict[str, int]:
    return {r[0]: int(r[1]) for r in conn.execute("SELECT source_id, source_key FROM sources ORDER BY source_id").fetchall()}


# ------------------------------------------------------------------------------------------------ rollup (CronJob)
class ReportRollup:
    def __init__(self, store: Any, lag_s: float = 90.0, retention_days: int = 400, max_windows: int = 672,
                 backfill_step_s: int = 3600, clock: Callable[[], float] = time.time) -> None:
        self.store, self.lag_s, self.retention_days = store, float(lag_s), int(retention_days)
        self.max_windows, self.backfill_step_s, self.clock = int(max_windows), int(backfill_step_s), clock

    def _t0(self, conn: Any, now: float) -> int:
        row = conn.execute("SELECT value FROM report_meta WHERE key = 'backfill_until'").fetchone()
        if row is not None:
            return int(row[0])
        t0 = st.bucket_of(now)
        conn.execute("INSERT INTO report_meta (key, value) VALUES ('backfill_until', %s) ON CONFLICT DO NOTHING", (float(t0),))
        return int(conn.execute("SELECT value FROM report_meta WHERE key = 'backfill_until'").fetchone()[0])

    def _window(self, conn: Any, key: int, start: int, end: int, meta: dict[str, float]) -> int:
        window = compute_window(conn, key, start, end)
        rows = {b: row for b, row in window.buckets.items() if start <= b < end}
        with conn.transaction():
            write_window(conn, key, start, end, window.intervals, rows, meta, window.ses)
        return window.rows

    def run(self, budget_s: float = 100.0) -> dict[str, Any]:
        started = time.monotonic()
        now = self.clock()
        out: dict[str, Any] = {"live_windows": 0, "backfill_steps": 0, "backfill_done": False, "pruned": {}, "complete": True, "locked": False,
                               "late_windows": 0, "ses_steps": 0}
        with self.store._conn() as conn:
            if not conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (LOCK,)).fetchone()[0]:
                out["locked"] = True                 # another run (a manual one) holds it
                return out
            try:
                t0 = self._t0(conn, now)
                out["live_windows"] = self.live(conn, now, t0, started, budget_s)
                if time.monotonic() - started < budget_s:
                    steps, done = self.backfill(conn, now, t0, started, budget_s)
                    out["backfill_steps"], out["backfill_done"] = steps, done
                    out["late_windows"] = self.late(conn, started, budget_s)          # after backfill: its cursors exist
                out["ses_steps"] = self.ses_backfill(conn, started, budget_s)
                last_prune = _meta(conn, "last_prune").get("last_prune", 0.0)
                if now - last_prune >= 3600 and time.monotonic() - started < budget_s:
                    out["pruned"] = self.prune(conn, now)
                    _set_meta(conn, {"last_prune": now})
                out["complete"] = time.monotonic() - started < budget_s
            finally:
                conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (LOCK,))
        log("report_rollup.done", **out)
        return out

    def live(self, conn: Any, now: float, t0: int, started: float, budget_s: float) -> int:
        cursors = _meta(conn, "live:")
        limit = st.bucket_of(now - self.lag_s)
        done = 0
        for sid, key in _sources(conn).items():
            cursor = int(cursors.get(f"live:{sid}", t0))
            n = 0
            while cursor + st.BUCKET_S <= limit and n < self.max_windows:
                if time.monotonic() - started > budget_s:
                    return done
                self._window(conn, key, cursor, cursor + st.BUCKET_S, {f"live:{sid}": cursor + st.BUCKET_S})
                cursor += st.BUCKET_S
                n += 1
                done += 1
        return done

    def _bounds(self, conn: Any, now: float, t0: int) -> tuple[dict[str, int], dict[str, int]]:
        meta = _meta(conn, "bf")
        if "bf_init" not in meta:
            values: dict[str, float] = {}
            for sid, key in _sources(conn).items():
                first = conn.execute("SELECT min(ts) FROM samples_1s WHERE source_key = %s", (key,)).fetchone()[0]
                if first is not None and first < t0:
                    values[f"bf_lo:{sid}"] = st.bucket_of(first)
                    values[f"bf:{sid}"] = t0
            values["bf_init"] = now
            with conn.transaction():
                _set_meta(conn, values)
            meta = _meta(conn, "bf")
        lows = {k[6:]: int(v) for k, v in meta.items() if k.startswith("bf_lo:")}
        curs = {k[3:]: int(v) for k, v in meta.items() if k.startswith("bf:")}
        return lows, curs

    def backfill(self, conn: Any, now: float, t0: int, started: float, budget_s: float) -> tuple[int, bool]:
        """Newest first across sources, one source-hour per step, until done or out of budget. Resumable (cursors in report_meta)."""
        lows, curs = self._bounds(conn, now, t0)
        keys = _sources(conn)
        steps = 0
        while time.monotonic() - started < budget_s:
            pending = [(cur, sid) for sid, cur in curs.items() if cur > lows.get(sid, cur) and sid in keys]
            if not pending:
                if "bf_done" not in _meta(conn, "bf_done"):
                    with conn.transaction():
                        _set_meta(conn, {"bf_done": now})
                return steps, True
            cur, sid = max(pending)
            lo = st.bucket_of(max(lows[sid], cur - self.backfill_step_s))
            self._window(conn, keys[sid], lo, cur, {f"bf:{sid}": lo})
            curs[sid] = lo
            steps += 1
        return steps, False

    def late(self, conn: Any, started: float, budget_s: float) -> int:
        """Compute again the quarter hours that got samples after they were rolled up (`report_dirty`). Ones the live rollup or
        the backfill has not reached are only dropped from the list; ones whose raw rows are partly pruned keep what they have."""
        pending = conn.execute("SELECT source_key, bucket FROM report_dirty ORDER BY bucket DESC, source_key LIMIT %s",
                               (self.max_windows,)).fetchall()
        if not pending:
            return 0
        meta = _meta(conn)
        ids = {key: sid for sid, key in _sources(conn).items()}
        done = 0
        for key, bucket in pending:
            if time.monotonic() - started > budget_s:
                break
            sid, start, end = ids.get(key), int(bucket), int(bucket) + st.BUCKET_S
            with conn.transaction():
                conn.execute("DELETE FROM report_dirty WHERE source_key = %s AND bucket = %s", (key, start))
                if sid is None or end > meta.get(f"live:{sid}", meta.get("backfill_until", 0.0)) or \
                        (meta.get(f"bf:{sid}", 0.0) > meta.get(f"bf_lo:{sid}", 0.0) and start < meta[f"bf:{sid}"]):
                    continue
                first = conn.execute("SELECT min(ts) FROM samples_1s WHERE source_key = %s", (key,)).fetchone()[0]
                if first is None or (start < first and conn.execute(
                        'SELECT 1 FROM report_intervals WHERE source_key = %s AND "end" > %s AND start < %s AND state <> %s LIMIT 1',
                        (key, start, first, st.UNKNOWN)).fetchone()):
                    continue
                window = compute_window(conn, key, start, end)
                _cut_intervals(conn, key, start, end)
                write_window(conn, key, start, end, window.intervals,
                             {b: row for b, row in window.buckets.items() if start <= b < end}, {}, window.ses)
                done += 1
        return done

    def ses_backfill(self, conn: Any, started: float, budget_s: float) -> int:
        """Availability method 2 for rows written without it (before 2.2.0, or by 2.1.0 after a rollback) whose raw samples are
        still there: one source-hour per step, newest first. Only `err_only_s` and `report_ses` are written; the rows left to do
        are the ones with `err_only_s` NULL, so it resumes by itself."""
        def top(key: int, floor_: int) -> int | None:
            return conn.execute("SELECT max(bucket) FROM report_15m WHERE source_key = %s AND bucket >= %s AND err_only_s IS NULL",
                                (key, floor_)).fetchone()[0]

        todo: dict[int, tuple[int, int]] = {}           # source_key -> (newest bucket left, first whole bucket of the raw rows)
        for key in _sources(conn).values():
            first = conn.execute("SELECT min(ts) FROM samples_1s WHERE source_key = %s", (key,)).fetchone()[0]
            if first is None:
                continue
            floor_ = st.bucket_of(first + st.BUCKET_S - 1e-6)           # a partly pruned quarter hour stays as it is
            newest = top(key, floor_)
            if newest is not None:
                todo[key] = (int(newest), floor_)
        steps = 0
        while todo and time.monotonic() - started < budget_s:
            key = max(todo, key=lambda k: todo[k][0])
            newest, floor_ = todo[key]
            start, end = max(floor_, newest + st.BUCKET_S - self.backfill_step_s), newest + st.BUCKET_S
            pieces, err_only = ses_window(conn, key, start, end)
            with conn.transaction():
                _replace_ses(conn, key, start, end, pieces)
                with conn.cursor() as cur:
                    cur.executemany("UPDATE report_15m SET err_only_s = %s WHERE source_key = %s AND bucket = %s",
                                    [(err_only.get(b, 0.0), key, b) for b in range(start, end, st.BUCKET_S)])
            steps += 1
            newest = top(key, floor_)
            if newest is None:
                del todo[key]
            else:
                todo[key] = (int(newest), floor_)
        return steps

    def prune(self, conn: Any, now: float, batch: int = 5000) -> dict[str, int]:
        cutoff = now - self.retention_days * 86400
        out = {}
        for table, where in (("report_15m", "bucket < %s"), ("report_intervals", '"end" < %s'), ("report_ses", '"end" < %s')):
            total = 0
            while True:
                n = conn.execute(f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table} WHERE {where} LIMIT %s)", (cutoff, batch)).rowcount
                total += n
                if n < batch:
                    break
            out[table] = total
        return out


def backfill_state(conn: Any, now: float) -> dict[str, Any]:
    """Same shape as the monolith's `Rollup.backfill_state` (`done`, `pct`, `until`, `covered_from`)."""
    meta = _meta(conn)
    t0 = meta.get("backfill_until")
    if t0 is None:
        return {"done": False, "pct": 0.0, "until": None, "covered_from": None, "started": False}
    lows = {k[6:]: v for k, v in meta.items() if k.startswith("bf_lo:")}
    curs = {k[3:]: v for k, v in meta.items() if k.startswith("bf:")}
    total = sum(t0 - lo for lo in lows.values())
    covered = sum(t0 - curs.get(sid, t0) for sid in lows)
    oldest = min([curs.get(sid, t0) for sid in lows] or [t0])
    return {"done": "bf_init" in meta and covered >= total, "pct": 100.0 if not total else round(100.0 * covered / total, 1),
            "until": t0, "covered_from": oldest, "started": "bf_init" in meta}


# ------------------------------------------------------------------------------------------------ reads (API)
def _merge_touching(intervals: list[list[Any]]) -> list[list[Any]]:
    return st.merge_touching(intervals)


def report_data(store: Any, sources: list[str] | None, start: float, end: float, now: float | None = None,
                parts: tuple[str, ...] = ("intervals", "buckets")) -> dict[str, Any]:
    """With "intervals" also `ses`: the pieces of availability method 2 per source (`streamscope.reporting.ses`), clipped.

    Intervals clipped to [start, end) and 15-minute rows of [bucket(start) - 15 min, bucket(end) + 30 min) per source, plus the
    live tail and a short not yet backfilled part computed from the raw rows (nothing written). `sources` None = every source."""
    now = time.time() if now is None else now
    b0, b1 = st.bucket_of(start) - st.BUCKET_S, st.bucket_of(end) + 2 * st.BUCKET_S
    with store._conn() as conn:
        known = _sources(conn)
        ids = sorted(known) if sources is None else sorted(s for s in set(sources) if s in known)
        meta = _meta(conn)
        t0 = meta.get("backfill_until")
        intervals: dict[str, list[list[Any]]] = {}
        buckets: list[dict[str, Any]] = []
        pieces: dict[str, list[list[Any]]] = {}
        processed: dict[str, set[int]] = {}
        tail_from = None
        keys = [known[s] for s in ids]
        by_key = {known[s]: s for s in ids}
        if keys and "intervals" in parts:
            for k, s, e, state, reason in conn.execute(
                    'SELECT source_key, start, "end", state, reason FROM report_intervals WHERE source_key = ANY(%s) AND "end" > %s AND start < %s '
                    "ORDER BY source_key, start", (keys, start, end)).fetchall():
                intervals.setdefault(by_key[k], []).append([max(s, start), min(e, end), state, reason])
            for k, s, e, flags in conn.execute('SELECT source_key, start, "end", flags FROM report_ses WHERE source_key = ANY(%s) AND "end" > %s '
                                               "AND start < %s ORDER BY source_key, start", (keys, start, end)).fetchall():
                pieces.setdefault(by_key[k], []).append([s, e, flags])
            for k, b in conn.execute("SELECT source_key, bucket FROM report_15m WHERE source_key = ANY(%s) AND bucket > %s AND bucket < %s "
                                     "AND err_only_s IS NOT NULL", (keys, start - st.BUCKET_S, end)).fetchall():
                processed.setdefault(by_key[k], set()).add(int(b))
        if keys and "buckets" in parts:
            cols = ",".join(ROW_FIELDS)
            for r in conn.execute(f"SELECT source_key, bucket, {cols} FROM report_15m WHERE source_key = ANY(%s) AND bucket >= %s AND bucket < %s "
                                  "ORDER BY source_key, bucket", (keys, b0, b1)).fetchall():
                buckets.append({"stream_id": by_key[r[0]], "bucket": int(r[1]), **dict(zip(ROW_FIELDS, r[2:]))})
        for sid in ids:
            key = known[sid]
            cursor = int(meta.get(f"live:{sid}", t0 if t0 is not None else st.bucket_of(now)))
            spans = []
            if max(cursor, st.bucket_of(start)) < end:
                spans.append((max(cursor, st.bucket_of(start)), end))
                tail_from = spans[-1][0] if tail_from is None else min(tail_from, spans[-1][0])
            if f"bf:{sid}" in meta:
                pending_hi: float | None = meta[f"bf:{sid}"]
            else:
                pending_hi = t0 if (t0 is not None and "bf_init" not in meta) else None
            pending_lo = meta.get(f"bf_lo:{sid}", 0.0)
            if pending_hi is not None and start < pending_hi and pending_hi > pending_lo:
                a, b = max(st.bucket_of(start), int(pending_lo)), min(int(pending_hi), st.bucket_of(end) + st.BUCKET_S, cursor)
                if a < b and b - a <= RAW_PENDING_S:
                    spans.append((a, b))
            for a, b in spans:
                window = compute_window(conn, key, a, int(b) if b == int(b) else b)
                if "intervals" in parts:
                    ivs = [[max(s0, start), min(e0, end), state, reason] for s0, e0, state, reason in window.intervals if e0 > start and s0 < end]
                    if ivs:
                        intervals[sid] = _merge_touching(intervals.get(sid, []) + ivs)
                    pieces[sid] = [x for x in pieces.get(sid, []) if not a <= x[0] < b] + window.ses
                    processed.setdefault(sid, set()).update(range(int(a), int(-(-b // 1)), st.BUCKET_S))
                if "buckets" in parts:
                    for bucket, row in window.buckets.items():
                        buckets.append({"stream_id": sid, "bucket": bucket, **{f: row.get(f, None if f in NULLABLE else 0) for f in ROW_FIELDS}})
        last_sample: dict[str, float] = {}
        if "intervals" in parts:            # report-service drops the trailing unknown of a source nobody configured (the monolith writes none)
            for sid in ids:
                row = conn.execute("SELECT ts FROM samples_1s WHERE source_key = %s ORDER BY ts DESC LIMIT 1", (known[sid],)).fetchone()
                if row is not None:
                    last_sample[sid] = float(row[0])
        firsts = conn.execute("SELECT min(start) FROM report_intervals").fetchone()[0]
        coverage = {"data_from": firsts, "backfill": backfill_state(conn, now), "tail_from": tail_from,
                    "lag_s": None, "tr101290_exact_from": None, "ses_exact_from": meta.get("ses_exact_from")}
    out = {"sources": ids, "intervals": intervals, "buckets": buckets, "coverage": coverage, "last_sample": last_sample}
    if "intervals" in parts:
        out["ses"] = {sid: ses.fill(pieces.get(sid, []), ivs, processed.get(sid, ()), start, end) for sid, ivs in intervals.items()}
    return out


def channel_history_data(store: Any, hours: int, ids: list[str] | None = None, now: float | None = None,
                         configured: set[str] | None = None) -> dict[str, Any]:
    """`ReportService.channel_history` of the single application on PostgreSQL. Five queries however many sources there are:
    stored intervals and severe pieces, and the raw samples since each source's live cursor. Writes nothing."""
    now = time.time() if now is None else now
    lo, since, until = channel_history.window(hours, now)
    with store._conn() as conn:
        known_sources = _sources(conn)
        if ids is not None:
            known_sources = {s: k for s, k in known_sources.items() if s in set(ids)}
        if configured is not None:                    # deleted channels are not listed (as the single application)
            known_sources = {s: k for s, k in known_sources.items() if s in configured}
        meta = _meta(conn)
        t0 = meta.get("backfill_until", 0.0)          # no rollup yet: everything comes from the raw samples
        by_key = {key: sid for sid, key in known_sources.items()}
        keys = list(by_key)
        tails = [max(float(int(meta.get(f"live:{by_key[k]}", t0))), lo, now - channel_history.TAIL_MAX_S) for k in keys]
        tail_of = {by_key[k]: t for k, t in zip(keys, tails)}
        channels: dict[str, tuple[list, list]] = {sid: ([], []) for sid in known_sources}
        rows: dict[int, list[tuple]] = {}
        if keys:
            for r in conn.execute(
                    f"SELECT s.source_key, {SES_COLUMNS} FROM unnest(%s::int[], %s::float8[]) AS w(source_key, tail) "
                    "JOIN samples_1s s ON s.source_key = w.source_key AND s.ts > w.tail - %s "
                    "WHERE s.ts > %s AND s.ts <= %s ORDER BY s.source_key, s.ts",
                    (keys, tails, channel_history.PREV_S, min(tails) - channel_history.PREV_S, now)).fetchall():
                rows.setdefault(r[0], []).append(tuple(r[1:]))
            for key, samples in rows.items():
                sid = by_key[key]
                channels[sid] = channel_history.sample_spans(samples, tail_of[sid], until)
            for k, s, e, state in conn.execute(
                    'SELECT source_key, start, "end", state FROM report_intervals WHERE source_key = ANY(%s) AND "end" > %s '
                    "AND start < %s AND state <> %s", (keys, lo, until, st.UNKNOWN)).fetchall():
                sid = by_key[k]
                if s < tail_of[sid]:
                    channels[sid][0].append((s, min(e, tail_of[sid])))
                    if state == st.NO_SIGNAL:
                        channels[sid][1].append((s, min(e, tail_of[sid]), 1))
            for k, s, e, flags in conn.execute(
                    'SELECT source_key, start, "end", flags FROM report_ses WHERE source_key = ANY(%s) AND "end" > %s '
                    "AND start < %s AND flags <> 0", (keys, lo, until)).fetchall():
                sid = by_key[k]
                if s < tail_of[sid]:
                    channels[sid][1].append((s, min(e, tail_of[sid]), flags))
    return channel_history.forget_before(channel_history.document(channels, hours, since, until), channel_history.removal_times(meta))


def parse_sources(raw: str | None) -> list[str] | None:
    if raw in (None, "", "*"):
        return None
    out = [s for s in raw.split(",") if s]
    if len(out) > 500:
        raise ValueError("at most 500 sources per request; page the list")
    for s in out:
        if len(s) > 253 or "\x00" in s:
            raise ValueError("invalid source id")
    return out


def parse_range(query: dict[str, str]) -> tuple[float, float]:
    try:
        start, end = float(query["from"]), float(query["to"])
    except (KeyError, ValueError):
        raise ValueError("from and to (epoch seconds) are required") from None
    if not (start == start and end == end) or start < 0 or end <= start:
        raise ValueError("choose a valid range: from < to")
    if end - start > MAX_RANGE_S:
        raise ValueError("a report range covers at most 400 days")
    return start, end
