"""Rollup (CronJob `metrics-service-rollup`, design 2.4): `samples_1s` -> `samples_1m` for every complete minute from the watermark to
now - rollup_lag, plus the minutes in `rollup_dirty` (late rows, sync repairs). Idempotent: `INSERT ... ON CONFLICT DO UPDATE`.
`pid_1m` and `srt_1m` are already per minute."""
from __future__ import annotations

import time
from typing import Any, Callable

from . import schema as S
from .log import log
from .partitions import Partitions

CHUNK_S = 3600


def _select(from_where: str) -> str:
    cols = ["s.source_key AS source_key", "(floor(s.ts / 60) * 60) AS minute", "count(*)::int AS n", "sum(s.bitrate_bps ORDER BY s.ts) AS bitrate_sum",
            "min(s.bitrate_bps) AS bitrate_min", "max(s.bitrate_bps) AS bitrate_max", "sum(s.pcr_drift_ppm ORDER BY s.ts) AS pcr_drift_sum",
            "count(s.pcr_drift_ppm)::int AS pcr_drift_n"]
    cols += [f"max(s.{c}) AS max_{c}" for c in S.MAX_COLUMNS] + [f"sum(s.{c}) AS sum_{c}" for c in S.SUM_COLUMNS]
    return f"SELECT {', '.join(cols)} FROM samples_1s s {from_where} GROUP BY s.source_key, floor(s.ts / 60) * 60"


COLUMNS = (["source_key", "minute", "n", "bitrate_sum", "bitrate_min", "bitrate_max", "pcr_drift_sum", "pcr_drift_n"] +
           [f"max_{c}" for c in S.MAX_COLUMNS] + [f"sum_{c}" for c in S.SUM_COLUMNS])
UPSERT_SET = ", ".join(f"{c} = excluded.{c}" for c in COLUMNS[2:])


def rollup_range_sql() -> str:
    return (f"INSERT INTO samples_1m ({', '.join(COLUMNS)}) {_select('WHERE s.ts >= %(lo)s AND s.ts < %(hi)s')} "
            f"ON CONFLICT (source_key, minute) DO UPDATE SET {UPSERT_SET}")


def rollup_dirty_sql() -> str:
    where = ("JOIN rollup_dirty d ON d.source_key = s.source_key AND s.ts >= d.minute AND s.ts < d.minute + 60 "
             "WHERE d.minute >= %(raw_floor)s AND d.minute < %(wm)s")
    return (f"INSERT INTO samples_1m ({', '.join(COLUMNS)}) {_select(where)} ON CONFLICT (source_key, minute) DO UPDATE SET {UPSERT_SET}")


def run(store: Any, rollup_lag_s: float = 120.0, budget_s: float = 200.0, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    started = time.monotonic()
    now = clock()
    parts = Partitions(store, store.raw_retention_hours, store.retention_days, store.ahead_hours, store.ahead_days, clock)
    target = float(int((now - rollup_lag_s) // 60) * 60)
    out = {"minutes_from": None, "minutes_to": None, "dirty_recomputed": 0, "dirty_dropped": 0, "complete": True}
    with store._conn() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'rollup_watermark'").fetchone()
        if row is not None:
            wm = float(row[0])
        else:
            first = conn.execute("SELECT min(ts) FROM samples_1s").fetchone()[0]
            wm = float(int(first // 60) * 60) if first is not None else target
        raw_floor = float(conn.execute("SELECT COALESCE((SELECT (value)::float8 FROM meta WHERE key = 'raw_floor'), 0)").fetchone()[0])
        # 1. late rows and repairs: minutes below the watermark whose raw rows changed
        with conn.transaction():
            gone = conn.execute("DELETE FROM rollup_dirty WHERE minute < %s RETURNING 1", (raw_floor,)).rowcount        # raw rows already dropped
            out["dirty_dropped"] = gone
            dirty = conn.execute("SELECT count(*) FROM rollup_dirty WHERE minute < %s", (wm,)).fetchone()[0]
            if dirty:
                conn.execute("DELETE FROM samples_1m m USING rollup_dirty d WHERE m.source_key = d.source_key AND m.minute = d.minute "
                             "AND d.minute >= %s AND d.minute < %s", (raw_floor, wm))
                conn.execute(rollup_dirty_sql(), {"raw_floor": raw_floor, "wm": wm})
                conn.execute("DELETE FROM rollup_dirty WHERE minute < %s", (wm,))
                out["dirty_recomputed"] = dirty
        # 2. new complete minutes, one hour per transaction so a long backlog makes progress and survives the deadline
        wm = max(wm, float(int((now - store.retention_days * S.DAY) // 60) * 60))
        out["minutes_from"] = wm
        while wm < target:
            if time.monotonic() - started > budget_s:
                out["complete"] = False
                break
            hi = min(target, wm + CHUNK_S)
            if not parts.available(S.MINUTE_TABLE, [wm, hi - 1]) >= {S.align(S.MINUTE_TABLE, wm), S.align(S.MINUTE_TABLE, hi - 1)}:
                out["complete"] = False                 # a daily partition is neither there nor allowed: nothing to write into
                break
            with conn.transaction():
                conn.execute(rollup_range_sql(), {"lo": wm, "hi": hi})
                conn.execute("INSERT INTO meta (key, value) VALUES ('rollup_watermark', %s::jsonb) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                             (repr(hi),))
            wm = hi
        out["minutes_to"] = wm
        conn.execute("INSERT INTO meta (key, value) VALUES ('rollup_watermark', %s::jsonb) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (repr(wm),))
    log("rollup.done", **{k: v for k, v in out.items()})
    return out
