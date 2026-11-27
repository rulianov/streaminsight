"""Alarm counts per 15 minutes for live-stream reports (cycle 22 W5, design docs/design/cycle22-live-stream-reports.md 4.3 and 5.2).

`GET /v1/alarms/counts?sources=a,b&from=&to=[&reasons=1]` -> `{"step": 900, "rows": [[source, bucket, code, priority, n], ...],
"reasons": [[ts, source, code, message], ...]}`: the monolith rollup's `SELECT CAST(ts/900 AS INTEGER)*900, code, priority, COUNT(*)
FROM alarms WHERE stream_id=? AND ts>=? AND ts<?` (streamscope/reporting/rollup.py, `compute_window`), and with `reasons=1` the
input-state alarms (INPUT_FAILED, INPUT_RECONNECT, RECEIVER_RESTART) report-service needs for the outage reason.

Alarm rows are kept `AL_RETENTION_DAYS` (30); reports cover 400 days. Table `alarm_counts_15m` keeps the counts beyond that:
* buckets newer than the split (now - retention + 1 day) are counted live from `alarms` (exact, whatever anti-entropy changed);
* older buckets come from the table. The hourly refresh (with the prune, under its own advisory lock) recomputes the last day up to
  now - 1 h and the two days around the split, so every bucket is snapshotted from its final rows just before they are pruned.
Retention of the table: `AL_COUNTS_RETENTION_DAYS` (400).
"""
from __future__ import annotations

import time
from typing import Any

BUCKET_S = 900
REASON_CODES = ("INPUT_FAILED", "INPUT_RECONNECT", "RECEIVER_RESTART")
MAX_SOURCES = 500
MAX_RANGE_S = 403 * 86400
LOCK = "alarm-service:counts"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS alarm_counts_15m (
  stream_id text COLLATE "C" NOT NULL, bucket bigint NOT NULL, code text COLLATE "C" NOT NULL, priority integer NOT NULL, n bigint NOT NULL,
  PRIMARY KEY (stream_id, bucket, code, priority)
);
CREATE INDEX IF NOT EXISTS alarm_counts_15m_bucket ON alarm_counts_15m (bucket);
INSERT INTO schema_version VALUES (2) ON CONFLICT DO NOTHING;
"""

LIVE_SQL = ("SELECT stream_id, (floor(ts / 900) * 900)::bigint AS b, code, priority, count(*) FROM alarms "
            "WHERE ts >= %s AND ts < %s {where} GROUP BY 1, 2, 3, 4")


def bucket_of(ts: float) -> int:
    return int(ts // BUCKET_S) * BUCKET_S


def split_ts(now: float, retention_days: float) -> int:
    """Buckets at or after this are counted from `alarms`; older ones come from `alarm_counts_15m`."""
    return bucket_of(now - (float(retention_days) - 1) * 86400)


def _where(sources: list[str] | None) -> tuple[str, list[Any]]:
    if sources is None:
        return "", []
    return "AND stream_id = ANY(%s)", [sources]


def counts(conn: Any, sources: list[str] | None, start: float, end: float, now: float, retention_days: float) -> list[list[Any]]:
    """Rows [source, bucket, code, priority, n] for alarms with start <= ts < end (bucketed by their own ts)."""
    split = split_ts(now, retention_days)
    where, args = _where(sources)
    out: list[list[Any]] = []
    if start < split:
        hi = min(end, split)
        # whole buckets from the table; a partial first/last bucket cannot be split again (stated in the report as quarter-hour rounding)
        out += [list(r) for r in conn.execute(
            f"SELECT stream_id, bucket, code, priority, n FROM alarm_counts_15m WHERE bucket >= %s AND bucket < %s {where}",
            (bucket_of(start), hi, *args)).fetchall()]
    if end > split:
        lo = max(start, split)
        out += [list(r) for r in conn.execute(LIVE_SQL.format(where=where), (lo, end, *args)).fetchall()]
    out.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    return out


def reasons(conn: Any, sources: list[str] | None, start: float, end: float) -> list[list[Any]]:
    where, args = _where(sources)
    return [list(r) for r in conn.execute(
        f"SELECT ts, stream_id, code, message FROM alarms WHERE ts >= %s AND ts < %s AND code = ANY(%s) {where} ORDER BY stream_id, ts",
        (start, end, list(REASON_CODES), *args)).fetchall()]


def refresh(conn: Any, now: float, retention_days: float, counts_retention_days: float, lag_s: float = 3600.0) -> dict[str, Any]:
    """Snapshot buckets into alarm_counts_15m (idempotent replace). Returns what it did; None-equivalent when another replica runs it."""
    out: dict[str, Any] = {"ranges": [], "rows": 0, "pruned": 0, "locked": False}
    with conn.transaction():
        if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (LOCK,)).fetchone()[0]:
            out["locked"] = True
            return out
        row = conn.execute("SELECT value FROM meta WHERE key = 'counts_watermark'").fetchone()
        top = bucket_of(now - lag_s)
        if row is None:
            first = conn.execute("SELECT min(ts) FROM alarms").fetchone()[0]
            lo = bucket_of(first) if first is not None else top
        else:
            lo = max(0, int(float(row[0])) - 86400)
        split = split_ts(now, retention_days)
        ranges = [(lo, top), (split - 86400, split + 86400)]
        for a, b in ranges:
            if a >= b:
                continue
            conn.execute("DELETE FROM alarm_counts_15m WHERE bucket >= %s AND bucket < %s", (a, b))
            n = conn.execute("INSERT INTO alarm_counts_15m (stream_id, bucket, code, priority, n) " + LIVE_SQL.format(where=""), (a, b)).rowcount
            out["rows"] += n
            out["ranges"].append([a, b])
        conn.execute("INSERT INTO meta (key, value) VALUES ('counts_watermark', %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (repr(float(max(top, lo))),))
        out["pruned"] = conn.execute("DELETE FROM alarm_counts_15m WHERE bucket < %s",
                                     (bucket_of(now - float(counts_retention_days) * 86400),)).rowcount
    return out


def parse(query: dict[str, str]) -> tuple[list[str] | None, float, float]:
    try:
        start, end = float(query["from"]), float(query["to"])
    except (KeyError, ValueError):
        raise ValueError("from and to (epoch seconds) are required") from None
    if not (start == start and end == end) or start < 0 or end <= start:
        raise ValueError("choose a valid range: from < to")
    if end - start > MAX_RANGE_S:
        raise ValueError("a counts range covers at most 400 days")
    if query.get("step") not in (None, "", "900"):
        raise ValueError("step must be 900")
    raw = query.get("sources")
    if raw in (None, "", "*"):
        return None, start, end
    ids = [s for s in raw.split(",") if s]
    if len(ids) > MAX_SOURCES:
        raise ValueError(f"at most {MAX_SOURCES} sources per request; page the list")
    return ids, start, end


def now() -> float:
    return time.time()
