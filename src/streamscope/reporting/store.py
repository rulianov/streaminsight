"""Report tables in the monolith SQLite database (cycle 22 W1, design 4.1).

All writes go through the monolith `Store` writer connection under `Store.lock`, in short transactions; all long reads use
the `Store._reading()` pool (separate read-only WAL connections, cycle 19), so telemetry inserts are never blocked by a scan.

Tables (additive; 0.15.0 ignores them):

* ``rpt_intervals(stream_id, start, end, state, reason)``: the timeline of an input as intervals of ``up``/``no_signal``/
  ``unknown`` (design 4.1 lists no_signal/unknown/disabled; ``up`` is stored as well so any custom range is exact to the
  second without counting; ``disabled`` comes from ``rpt_source_history`` at report time).
* ``rpt_15m``: 15-minute counters per input (state seconds, errored seconds, bitrate, network, SRT/RIST, alarm counts).
* ``rpt_codes_15m(stream_id, bucket, kind, code, priority, n)``: kind ``alarm`` and ``scte35`` (rollup), ``tr101290``
  (exact counter deltas written by the monitor every minute).
* ``rpt_source_history``: one row per change of an input's name/enabled/removed state (forward only).
* ``rpt_definitions``, ``rpt_sets``, ``rpt_maintenance``: configuration documents (JSON), never pruned.
* ``rpt_runs``: run log (period, trigger, status, files, delivery).
* ``rpt_meta``: rollup cursors, backfill bounds, ``tr101290_exact_from``, ``ses_exact_from``.
* ``rpt_ses(stream_id, start, end, flags)`` and ``rpt_15m.err_only_s`` (2.2.0, availability method 2, `reporting.ses`):
  severe seconds, and time without per-second flags (flags 0). 2.1.0 ignores both and leaves ``err_only_s`` NULL.
"""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Iterable

from .state import BUCKET_FIELDS, BUCKET_S

if TYPE_CHECKING:  # pragma: no cover
    from ..store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS rpt_intervals (
    stream_id TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, state TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '', PRIMARY KEY(stream_id, start, state)
);
CREATE INDEX IF NOT EXISTS rpt_intervals_end ON rpt_intervals(stream_id, end);
CREATE INDEX IF NOT EXISTS rpt_intervals_start ON rpt_intervals(start);
CREATE TABLE IF NOT EXISTS rpt_15m (
    stream_id TEXT NOT NULL, bucket INTEGER NOT NULL,
    up_s REAL NOT NULL DEFAULT 0, no_signal_s REAL NOT NULL DEFAULT 0, unknown_s REAL NOT NULL DEFAULT 0,
    errored_s REAL NOT NULL DEFAULT 0,
    br_n INTEGER NOT NULL DEFAULT 0, br_sum REAL NOT NULL DEFAULT 0, br_min REAL, br_max REAL,
    loss_ts INTEGER NOT NULL DEFAULT 0, cc INTEGER NOT NULL DEFAULT 0, tei INTEGER NOT NULL DEFAULT 0,
    sync INTEGER NOT NULL DEFAULT 0, socket_drops INTEGER NOT NULL DEFAULT 0,
    df_max REAL, mlr_max REAL, pcr_oj_max REAL,
    srt_n INTEGER NOT NULL DEFAULT 0, srt_unique INTEGER NOT NULL DEFAULT 0, srt_lost INTEGER NOT NULL DEFAULT 0,
    srt_dropped INTEGER NOT NULL DEFAULT 0, srt_retx INTEGER NOT NULL DEFAULT 0, srt_belated INTEGER NOT NULL DEFAULT 0,
    rtt_sum REAL NOT NULL DEFAULT 0, rtt_n INTEGER NOT NULL DEFAULT 0, rtt_min REAL, rtt_max REAL,
    alarms_p1 INTEGER NOT NULL DEFAULT 0, alarms_p2 INTEGER NOT NULL DEFAULT 0, alarms_p3 INTEGER NOT NULL DEFAULT 0,
    scte35_n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(stream_id, bucket)
);
CREATE INDEX IF NOT EXISTS rpt_15m_bucket ON rpt_15m(bucket);
CREATE TABLE IF NOT EXISTS rpt_codes_15m (
    stream_id TEXT NOT NULL, bucket INTEGER NOT NULL, kind TEXT NOT NULL, code TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0, n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(stream_id, bucket, kind, code, priority)
);
CREATE INDEX IF NOT EXISTS rpt_codes_15m_bucket ON rpt_codes_15m(bucket);
CREATE TABLE IF NOT EXISTS rpt_ses (
    stream_id TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, flags INTEGER NOT NULL,
    PRIMARY KEY(stream_id, start)
);
CREATE INDEX IF NOT EXISTS rpt_ses_end ON rpt_ses(end);
CREATE TABLE IF NOT EXISTS rpt_source_history (
    ts REAL NOT NULL, stream_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
    removed INTEGER NOT NULL DEFAULT 0, protocol TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS rpt_source_history_stream ON rpt_source_history(stream_id, ts);
CREATE TABLE IF NOT EXISTS rpt_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rpt_definitions (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, revision TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rpt_sets (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, revision TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rpt_maintenance (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, revision TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rpt_runs (
    id TEXT PRIMARY KEY, definition_id TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '',
    trigger TEXT NOT NULL, period_start REAL NOT NULL, period_end REAL NOT NULL, zone TEXT NOT NULL DEFAULT 'UTC',
    status TEXT NOT NULL, created REAL NOT NULL, finished REAL, data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS rpt_runs_definition ON rpt_runs(definition_id, trigger, period_start);
CREATE INDEX IF NOT EXISTS rpt_runs_created ON rpt_runs(created);
"""

DATA_TABLES = ("rpt_15m", "rpt_codes_15m", "rpt_intervals", "rpt_ses")  # per-input aggregates (cleared with the input's history)
CLEAN_TABLES = (*DATA_TABLES, "rpt_runs")                      # cleared by "clean database" (definitions are kept)
DOC_TABLES = {"definitions": "rpt_definitions", "sets": "rpt_sets", "maintenance": "rpt_maintenance"}
SRT_FIELDS = ("srt_n", "srt_unique", "srt_lost", "srt_dropped", "srt_retx", "srt_belated", "rtt_sum", "rtt_n", "rtt_min",
              "rtt_max")
ALARM_FIELDS = ("alarms_p1", "alarms_p2", "alarms_p3", "scte35_n")
ROW_FIELDS = (*BUCKET_FIELDS, *SRT_FIELDS, *ALARM_FIELDS, "err_only_s")
NULLABLE_FIELDS = ("br_min", "br_max", "df_max", "mlr_max", "pcr_oj_max", "rtt_min", "rtt_max", "err_only_s")


def ensure_schema(db: Any) -> None:
    """Create the report tables (idempotent). Called from `Store.__init__` on the writer connection."""
    db.executescript(SCHEMA)
    if not any(r[1] == "err_only_s" for r in db.execute("PRAGMA table_info(rpt_15m)")):
        db.execute("ALTER TABLE rpt_15m ADD COLUMN err_only_s REAL")       # 2.2.0; nullable, no table rewrite
    db.execute("INSERT OR IGNORE INTO rpt_meta(key, value) VALUES('ses_exact_from', ?)", (str(time.time()),))
    db.execute("INSERT OR IGNORE INTO rpt_meta(key, value) VALUES('schema', '1')")
    # exact TR 101 290 counts exist from the first start of a version that writes them (design G3)
    db.execute("INSERT OR IGNORE INTO rpt_meta(key, value) VALUES('tr101290_exact_from', ?)", (str(time.time()),))
    db.commit()


def tr101290_minute(db: Any, stream_id: str, ts: float, counts: dict[str, tuple[int, int]]) -> None:
    """Add one minute of exact TR 101 290 counter deltas (`{code: (priority, n)}`) to its 15-minute bucket. Caller holds the
    writer lock."""
    bucket = int(ts // BUCKET_S) * BUCKET_S
    db.executemany(
        "INSERT INTO rpt_codes_15m(stream_id,bucket,kind,code,priority,n) VALUES(?,?,'tr101290',?,?,?) "
        "ON CONFLICT(stream_id,bucket,kind,code,priority) DO UPDATE SET n=n+excluded.n",
        [(stream_id, bucket, str(code)[:40], int(priority), int(n)) for code, (priority, n) in counts.items() if n > 0],
    )


class ReportStore:
    def __init__(self, store: "Store") -> None:
        self.store = store

    # ------------------------------------------------------------------ meta
    def meta(self, key: str, default: str | None = None) -> str | None:
        with self.store._reading() as db:
            row = db.execute("SELECT value FROM rpt_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def meta_prefix(self, prefix: str) -> dict[str, str]:
        with self.store._reading() as db:
            rows = db.execute("SELECT key, value FROM rpt_meta WHERE key >= ? AND key < ?", (prefix, prefix + "￿"))
            return {r[0]: r[1] for r in rows}

    def set_meta(self, values: dict[str, Any]) -> None:
        with self.store.lock, self.store.db:
            self.store.db.executemany("INSERT INTO rpt_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
                                      "value=excluded.value", [(k, str(v)) for k, v in values.items()])

    # ------------------------------------------------------------------ rollup writes
    def write_window(self, stream_id: str, start: int, end: int, intervals: list[list[Any]],
                     rows: dict[int, dict[str, Any]], codes: list[tuple[int, str, str, int, int]],
                     meta: dict[str, Any], ses: Iterable[Any] = ()) -> None:
        """Replace the window [start, end) of one input in one short transaction, together with the cursor in `meta`.

        Intervals touching the stored neighbour at `start` (ending there) or at `end` (starting there) with the same state
        are merged into it, so an input that is up for a month is one row, not one per window."""
        db = self.store.db
        with self.store.lock, db:
            db.execute("DELETE FROM rpt_15m WHERE stream_id=? AND bucket>=? AND bucket<?", (stream_id, start, end))
            db.execute("DELETE FROM rpt_codes_15m WHERE stream_id=? AND bucket>=? AND bucket<? AND kind IN ('alarm','scte35')",
                       (stream_id, start, end))
            db.execute("DELETE FROM rpt_intervals WHERE stream_id=? AND start>=? AND end<=?", (stream_id, start, end))
            if rows:
                cols = ",".join(ROW_FIELDS)
                db.executemany(
                    f"INSERT INTO rpt_15m(stream_id,bucket,{cols}) VALUES(?,?,{','.join('?' * len(ROW_FIELDS))})",
                    [(stream_id, b, *(row.get(f, None if f in NULLABLE_FIELDS else 0) for f in ROW_FIELDS))
                     for b, row in sorted(rows.items())])
            self._replace_ses(db, stream_id, start, end, ses)
            if codes:
                db.executemany("INSERT INTO rpt_codes_15m(stream_id,bucket,kind,code,priority,n) VALUES(?,?,?,?,?,?) "
                               "ON CONFLICT(stream_id,bucket,kind,code,priority) DO UPDATE SET n=excluded.n",
                               [(stream_id, *c) for c in codes])
            pieces = [list(i) + ([""] if len(i) < 4 else []) for i in intervals]
            if pieces and pieces[0][0] == start:
                row = db.execute("SELECT start, reason FROM rpt_intervals WHERE stream_id=? AND end=? AND state=?",
                                 (stream_id, start, pieces[0][2])).fetchone()
                if row:
                    db.execute("DELETE FROM rpt_intervals WHERE stream_id=? AND start=? AND state=?",
                               (stream_id, row[0], pieces[0][2]))
                    pieces[0][0], pieces[0][3] = row[0], row[1] or pieces[0][3]
            if pieces and pieces[-1][1] == end:
                row = db.execute("SELECT end, reason FROM rpt_intervals WHERE stream_id=? AND start=? AND state=?",
                                 (stream_id, end, pieces[-1][2])).fetchone()
                if row:
                    db.execute("DELETE FROM rpt_intervals WHERE stream_id=? AND start=? AND state=?",
                               (stream_id, end, pieces[-1][2]))
                    pieces[-1][1], pieces[-1][3] = row[0], pieces[-1][3] or row[1]
            db.executemany("INSERT OR REPLACE INTO rpt_intervals(stream_id,start,end,state,reason) VALUES(?,?,?,?,?)",
                           [(stream_id, s, e, state, reason or "") for s, e, state, reason in pieces])
            if meta:
                db.executemany("INSERT INTO rpt_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               [(k, str(v)) for k, v in meta.items()])

    @staticmethod
    def _replace_ses(db: Any, stream_id: str, start: int, end: int, pieces: Iterable[Any]) -> None:
        db.execute("DELETE FROM rpt_ses WHERE stream_id=? AND start>=? AND start<?", (stream_id, start, end))
        db.executemany("INSERT OR REPLACE INTO rpt_ses(stream_id,start,end,flags) VALUES(?,?,?,?)",
                       [(stream_id, s, e, int(flags)) for s, e, flags in pieces])

    def write_ses(self, stream_id: str, start: int, end: int, pieces: Iterable[Any], err_only: dict[int, float]) -> None:
        """Method 2 of already stored 15-minute rows: the pieces, and `err_only_s` (0 when the window has none)."""
        db = self.store.db
        with self.store.lock, db:
            self._replace_ses(db, stream_id, start, end, pieces)
            db.executemany("UPDATE rpt_15m SET err_only_s=? WHERE stream_id=? AND bucket=?",
                           [(err_only.get(b, 0.0), stream_id, b) for b in range(start, end, BUCKET_S)])

    def ses(self, start: float, end: float) -> dict[str, list[list[Any]]]:
        """Stored pieces overlapping [start, end) per input."""
        out: dict[str, list[list[Any]]] = {}
        with self.store._reading() as db:
            for sid, s, e, flags in db.execute("SELECT stream_id, start, end, flags FROM rpt_ses WHERE end > ? AND start < ? "
                                               "ORDER BY stream_id, start", (start, end)):
                out.setdefault(sid, []).append([s, e, flags])
        return out

    def processed(self, start: float, end: float) -> dict[str, set[int]]:
        """15-minute buckets overlapping [start, end) that method 2 was computed for, per input."""
        out: dict[str, set[int]] = {}
        with self.store._reading() as db:
            for sid, bucket in db.execute("SELECT stream_id, bucket FROM rpt_15m WHERE bucket > ? AND bucket < ? AND "
                                          "err_only_s IS NOT NULL", (start - BUCKET_S, end)):
                out.setdefault(sid, set()).add(bucket)
        return out

    def append_history(self, rows: Iterable[tuple[float, str, str, bool, bool, str]]) -> None:
        rows = list(rows)
        if not rows:
            return
        with self.store.lock, self.store.db:
            self.store.db.executemany("INSERT INTO rpt_source_history(ts,stream_id,name,enabled,removed,protocol) "
                                      "VALUES(?,?,?,?,?,?)", [(t, s, n, int(e), int(r), p) for t, s, n, e, r, p in rows])

    # ------------------------------------------------------------------ reads
    def latest_history(self) -> dict[str, dict[str, Any]]:
        with self.store._reading() as db:
            rows = db.execute("SELECT h.* FROM rpt_source_history h JOIN (SELECT stream_id, MAX(rowid) AS r FROM "
                              "rpt_source_history GROUP BY stream_id) m ON h.rowid = m.r").fetchall()
        return {r["stream_id"]: dict(r) for r in rows}

    def history(self, until: float) -> dict[str, list[dict[str, Any]]]:
        with self.store._reading() as db:
            rows = db.execute("SELECT * FROM rpt_source_history WHERE ts <= ? ORDER BY stream_id, ts, rowid",
                              (until,)).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(r["stream_id"], []).append(dict(r))
        return out

    def intervals(self, start: float, end: float, stream_ids: list[str] | None = None) -> dict[str, list[list[Any]]]:
        """Stored intervals overlapping [start, end), clipped to it, per input."""
        out: dict[str, list[list[Any]]] = {}
        with self.store._reading() as db:
            if stream_ids is None:
                rows = db.execute("SELECT stream_id, start, end, state, reason FROM rpt_intervals WHERE end > ? AND start < ? "
                                  "ORDER BY stream_id, start", (start, end))
            else:
                rows = (r for sid in stream_ids for r in db.execute(
                    "SELECT stream_id, start, end, state, reason FROM rpt_intervals WHERE stream_id=? AND end > ? AND "
                    "start < ? ORDER BY start", (sid, start, end)).fetchall())
            for sid, s, e, state, reason in rows:
                out.setdefault(sid, []).append([max(s, start), min(e, end), state, reason])
        return out

    def first_interval(self) -> dict[str, float]:
        with self.store._reading() as db:
            return {r[0]: r[1] for r in db.execute("SELECT stream_id, MIN(start) FROM rpt_intervals GROUP BY stream_id")}

    def buckets(self, b0: int, b1: int) -> list[dict[str, Any]]:
        with self.store._reading() as db:
            rows = db.execute("SELECT * FROM rpt_15m WHERE bucket >= ? AND bucket < ? ORDER BY stream_id, bucket",
                              (b0, b1)).fetchall()
        return [dict(r) for r in rows]

    def codes(self, b0: int, b1: int) -> list[tuple[str, int, str, str, int, int]]:
        with self.store._reading() as db:
            rows = db.execute("SELECT stream_id, bucket, kind, code, priority, n FROM rpt_codes_15m WHERE bucket >= ? AND "
                              "bucket < ?", (b0, b1)).fetchall()
        return [tuple(r) for r in rows]

    def stream_names_from_data(self, start: float, end: float) -> set[str]:
        with self.store._reading() as db:
            return {r[0] for r in db.execute("SELECT DISTINCT stream_id FROM rpt_intervals WHERE end > ? AND start < ?",
                                             (start, end))}

    # ------------------------------------------------------------------ documents (definitions, sets, maintenance)
    def docs(self, kind: str) -> list[dict[str, Any]]:
        table = DOC_TABLES[kind]
        with self.store._reading() as db:
            rows = db.execute(f"SELECT data, revision, created, updated FROM {table} ORDER BY created").fetchall()
        return [{**json.loads(r[0]), "revision": r[1], "created": r[2], "updated": r[3]} for r in rows]

    def doc(self, kind: str, doc_id: str) -> dict[str, Any] | None:
        table = DOC_TABLES[kind]
        with self.store._reading() as db:
            r = db.execute(f"SELECT data, revision, created, updated FROM {table} WHERE id=?", (doc_id,)).fetchone()
        return {**json.loads(r[0]), "revision": r[1], "created": r[2], "updated": r[3]} if r else None

    def save_doc(self, kind: str, doc: dict[str, Any], revision: str | None, limit: int) -> dict[str, Any]:
        """Create or update; `revision` must match the stored one on update (optimistic concurrency)."""
        import secrets
        table = DOC_TABLES[kind]
        now = time.time()
        body = {k: v for k, v in doc.items() if k not in ("revision", "created", "updated")}
        new_rev = secrets.token_hex(6)
        db = self.store.db
        with self.store.lock, db:
            row = db.execute(f"SELECT revision, created FROM {table} WHERE id=?", (body["id"],)).fetchone()
            if row is None:
                if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] >= limit:
                    raise ValueError(f"at most {limit} {kind} can be stored")
                created = now
            else:
                if revision is not None and revision != row[0]:
                    raise ConflictError(f"this {kind[:-1] if kind != 'maintenance' else 'window'} was changed elsewhere; reload it")
                created = row[1]
            db.execute(f"INSERT OR REPLACE INTO {table}(id,data,revision,created,updated) VALUES(?,?,?,?,?)",
                       (body["id"], json.dumps(body, separators=(",", ":")), new_rev, created, now))
        return {**body, "revision": new_rev, "created": created, "updated": now}

    def delete_doc(self, kind: str, doc_id: str) -> bool:
        table = DOC_TABLES[kind]
        with self.store.lock, self.store.db:
            return self.store.db.execute(f"DELETE FROM {table} WHERE id=?", (doc_id,)).rowcount > 0

    # ------------------------------------------------------------------ runs
    def add_run(self, run: dict[str, Any]) -> bool:
        """Insert a run; False when a scheduled run for the same definition and period exists (claim)."""
        db = self.store.db
        with self.store.lock, db:
            if run["trigger"] == "schedule" and db.execute(
                    "SELECT 1 FROM rpt_runs WHERE definition_id=? AND trigger='schedule' AND period_start=?",
                    (run["definition_id"], run["period_start"])).fetchone():
                return False
            db.execute("INSERT INTO rpt_runs(id,definition_id,name,trigger,period_start,period_end,zone,status,created,"
                       "finished,data) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (run["id"], run["definition_id"], run["name"], run["trigger"], run["period_start"],
                        run["period_end"], run["zone"], run["status"], run["created"], run.get("finished"),
                        json.dumps(run.get("data") or {}, separators=(",", ":"))))
        return True

    def update_run(self, run_id: str, status: str | None = None, finished: float | None = None,
                   data: dict[str, Any] | None = None) -> None:
        db = self.store.db
        with self.store.lock, db:
            row = db.execute("SELECT data FROM rpt_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return
            merged = {**json.loads(row[0]), **(data or {})}
            db.execute("UPDATE rpt_runs SET status=COALESCE(?,status), finished=COALESCE(?,finished), data=? WHERE id=?",
                       (status, finished, json.dumps(merged, separators=(",", ":"), default=str), run_id))

    @staticmethod
    def _run_row(r: Any) -> dict[str, Any]:
        d = dict(r)
        d.update(json.loads(d.pop("data") or "{}"))
        return d

    def runs(self, limit: int = 50, definition_id: str | None = None) -> list[dict[str, Any]]:
        with self.store._reading() as db:
            if definition_id:
                rows = db.execute("SELECT * FROM rpt_runs WHERE definition_id=? ORDER BY created DESC LIMIT ?",
                                  (definition_id, limit)).fetchall()
            else:
                rows = db.execute("SELECT * FROM rpt_runs ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        return [self._run_row(r) for r in rows]

    def run(self, run_id: str) -> dict[str, Any] | None:
        with self.store._reading() as db:
            r = db.execute("SELECT * FROM rpt_runs WHERE id=?", (run_id,)).fetchone()
        return self._run_row(r) if r else None

    def scheduled_periods(self, definition_id: str, since: float) -> set[float]:
        with self.store._reading() as db:
            return {r[0] for r in db.execute("SELECT period_start FROM rpt_runs WHERE definition_id=? AND trigger='schedule' "
                                             "AND period_start >= ?", (definition_id, since))}

    def fail_interrupted_runs(self) -> None:
        with self.store.lock, self.store.db:
            self.store.db.execute("UPDATE rpt_runs SET status='failed', finished=?, data=json_set(data, '$.error', "
                                  "'service restarted before the run finished') WHERE status IN ('queued','running','sending')",
                                  (time.time(),))

    # ------------------------------------------------------------------ retention
    def prune(self, cutoff: float, run_cutoff: float, batch: int = 5000, pause: float = 0.005) -> dict[str, int]:
        """Delete report aggregates older than `cutoff` and runs older than `run_cutoff`, `batch` rows per transaction."""
        deleted: dict[str, int] = {}
        for table, where, arg in (("rpt_15m", "bucket < ?", cutoff), ("rpt_codes_15m", "bucket < ?", cutoff),
                                  ("rpt_intervals", "end < ?", cutoff), ("rpt_ses", "end < ?", cutoff), ("rpt_runs", "created < ?", run_cutoff),
                                  ("rpt_source_history", "ts < ? AND rowid NOT IN (SELECT MAX(rowid) FROM "
                                   "rpt_source_history GROUP BY stream_id)", cutoff)):
            total = 0
            while True:
                with self.store.lock, self.store.db:
                    n = self.store.db.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} "
                                              f"LIMIT ?)", (arg, batch)).rowcount
                total += n
                if n < batch:
                    break
                time.sleep(pause)
            deleted[table] = total
        return deleted

    def old_run_ids(self, run_cutoff: float) -> list[str]:
        with self.store._reading() as db:
            return [r[0] for r in db.execute("SELECT id FROM rpt_runs WHERE created < ?", (run_cutoff,))]


class ConflictError(ValueError):
    """Optimistic-concurrency conflict (HTTP 409)."""
