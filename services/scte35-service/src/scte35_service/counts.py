"""SCTE-35 counts per 15 minutes for live-stream reports (cycle 22 W5, design docs/design/cycle22-live-stream-reports.md 4.3 and 5.2).

`GET /v1/scte35/counts?sources=a,b&from=&to=` -> `{"step": 900, "rows": [[source, bucket, command, n], ...]}`: the monolith rollup's
`SELECT CAST(ts/900 AS INTEGER)*900, command, COUNT(*) FROM scte35 WHERE stream_id=? AND ts>=? AND ts<? GROUP BY b, command`
(streamscope/reporting/rollup.py, `compute_window`), live events only (`kind = 'live'`: file analyses are not input events).

Events are kept `SC_RETENTION_DAYS` (30); reports cover 400 days, so `scte35_counts_15m` keeps the counts: buckets newer than the split
(now - retention + 1 day) are counted from `scte35`, older ones come from the table, which the hourly refresh (before the prune, under
an advisory lock) recomputes for the last day up to now - 1 h and for the two days around the split. Table retention
`SC_COUNTS_RETENTION_DAYS` (400).
"""
from __future__ import annotations

from typing import Any

BUCKET_S = 900
MAX_SOURCES = 500
MAX_RANGE_S = 403 * 86400
LOCK = "scte35-service:counts"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scte35_counts_15m (
  stream_id text COLLATE "C" NOT NULL, bucket bigint NOT NULL, command text COLLATE "C" NOT NULL, n bigint NOT NULL,
  PRIMARY KEY (stream_id, bucket, command)
);
CREATE INDEX IF NOT EXISTS scte35_counts_15m_bucket ON scte35_counts_15m (bucket);
INSERT INTO schema_version VALUES (2) ON CONFLICT DO NOTHING;
"""

LIVE_SQL = ("SELECT stream_id, (floor(ts / 900) * 900)::bigint AS b, command, count(*) FROM scte35 "
            "WHERE kind = 'live' AND ts >= %s AND ts < %s {where} GROUP BY 1, 2, 3")


def bucket_of(ts: float) -> int:
    return int(ts // BUCKET_S) * BUCKET_S


def split_ts(now: float, retention_days: float) -> int:
    return bucket_of(now - (float(retention_days) - 1) * 86400)


def _where(sources: list[str] | None) -> tuple[str, list[Any]]:
    return ("", []) if sources is None else ("AND stream_id = ANY(%s)", [sources])


def counts(conn: Any, sources: list[str] | None, start: float, end: float, now: float, retention_days: float) -> list[list[Any]]:
    split = split_ts(now, retention_days)
    where, args = _where(sources)
    out: list[list[Any]] = []
    if start < split:
        out += [list(r) for r in conn.execute(
            f"SELECT stream_id, bucket, command, n FROM scte35_counts_15m WHERE bucket >= %s AND bucket < %s {where}",
            (bucket_of(start), min(end, split), *args)).fetchall()]
    if end > split:
        out += [list(r) for r in conn.execute(LIVE_SQL.format(where=where), (max(start, split), end, *args)).fetchall()]
    out.sort(key=lambda r: (r[0], r[1], r[2]))
    return out


def refresh(conn: Any, now: float, retention_days: float, counts_retention_days: float, lag_s: float = 3600.0) -> dict[str, Any]:
    out: dict[str, Any] = {"ranges": [], "rows": 0, "pruned": 0, "locked": False}
    with conn.transaction():
        if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (LOCK,)).fetchone()[0]:
            out["locked"] = True
            return out
        row = conn.execute("SELECT value FROM meta WHERE key = 'counts_watermark'").fetchone()
        top = bucket_of(now - lag_s)
        if row is None:
            first = conn.execute("SELECT min(ts) FROM scte35 WHERE kind = 'live'").fetchone()[0]
            lo = bucket_of(first) if first is not None else top
        else:
            lo = max(0, int(float(row[0])) - 86400)
        split = split_ts(now, retention_days)
        for a, b in ((lo, top), (split - 86400, split + 86400)):
            if a >= b:
                continue
            conn.execute("DELETE FROM scte35_counts_15m WHERE bucket >= %s AND bucket < %s", (a, b))
            out["rows"] += conn.execute("INSERT INTO scte35_counts_15m (stream_id, bucket, command, n) " + LIVE_SQL.format(where=""),
                                        (a, b)).rowcount
            out["ranges"].append([a, b])
        conn.execute("INSERT INTO meta (key, value) VALUES ('counts_watermark', %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (repr(float(max(top, lo))),))
        out["pruned"] = conn.execute("DELETE FROM scte35_counts_15m WHERE bucket < %s",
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
