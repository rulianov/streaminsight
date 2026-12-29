"""Spikes S1 (float order) and S2 (pid order), design 8.1, as a library and a command:

    python -m metrics_service.spike --legacy-db /var/lib/streamscope/streamscope.db --stream S --hours 24 --schema msspike   (MS_DB_URL in the environment)

Copies the rows of one stream (read-only ATTACH of the legacy file) into a scratch SQLite created by the REAL baseline `Store`, loads the same rows
into a scratch PostgreSQL schema through the writer code path (Applier), then runs the baseline queries (`metric_series`, `bitrate_series`,
`pid_rows`, `srt_history`) on both for the buckets of the UI presets and compares `json.dumps` byte for byte. It prints the SQLite version: the
cluster's legacy-core runs 3.40.1 (plain running sums); a newer SQLite sums with compensation, which can differ in the last bit from PostgreSQL.
Exit code 0 = identical, 1 = differences (details on stdout)."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import schema as S

BUCKETS = (1, 4, 24, 96, 672, 2880)
RESOLUTIONS = (60, 120, 2880)


def ops_from_sqlite(path: Path | str) -> list[dict[str, Any]]:
    """What legacy-bridge 1.2.0 plus the decoder produce for every row of the three tables, ordered by ts."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ops: list[dict[str, Any]] = []
    cols = ["ts", "stream_id"] + list(S.ROW_COLUMNS)
    if any(r[1] == "ses_flags" for r in db.execute("PRAGMA table_info(metrics)")):         # written by 2.2.0
        cols.append("ses_flags")
    for r in db.execute(f"SELECT {', '.join(cols)} FROM metrics ORDER BY ts"):
        d = dict(zip(cols, r))
        ops.append({"op": "sample", "origin": 1, "source_id": d.pop("stream_id"), "ts": d["ts"], "row": d, "srt": None, "active": True, "boot": ""})
    groups: dict[tuple[str, float], list[tuple[int, float]]] = {}
    for ts, sid, pid, rate in db.execute("SELECT ts, stream_id, pid, bitrate FROM pid_metrics ORDER BY ts, rowid"):
        groups.setdefault((sid, ts), []).append((pid, rate))
    for (sid, ts), rates in groups.items():
        ops.append({"op": "pid", "origin": 1, "source_id": sid, "ts": ts, "rates": rates, "active": True})
    srt_cols = ["ts", "stream_id"] + list(S.SRT_COLUMNS)
    for r in db.execute(f"SELECT {', '.join(srt_cols)} FROM srt_metrics ORDER BY ts"):
        d = dict(zip(srt_cols, r))
        ops.append({"op": "srt", "origin": 1, "source_id": d.pop("stream_id"), "ts": d.pop("ts"), "values": d})
    db.close()
    ops.sort(key=lambda o: o["ts"])
    for i, op in enumerate(ops, 1):
        op["seq"] = i
    return ops


def load_ops(store: Any, ops: list[dict[str, Any]], chunk: int = 2000, clock: Any = time.time) -> Any:
    from .applier import Applier
    from .partitions import Partitions
    applier = Applier(store, Partitions(store, store.raw_retention_hours, store.retention_days, store.ahead_hours, store.ahead_days, clock), clock)
    for i in range(0, len(ops), chunk):
        part = ops[i:i + chunk]
        applier.apply_batch(part, part[-1]["seq"])
    return applier


def copy_rows(src_path: str, dst_path: Path, stream_id: str, since: float, until: float) -> dict[str, int]:
    """Rows of one stream from the (read-only) source into a scratch SQLite created by the baseline Store."""
    from streamscope.store import Store
    Store(dst_path).db.close()
    db = sqlite3.connect(dst_path, uri=True)
    db.execute("ATTACH DATABASE ? AS src", (f"file:{src_path}?mode=ro",))
    counts = {}
    for table in ("metrics", "pid_metrics", "srt_metrics"):
        columns = ", ".join(r[1] for r in db.execute(f"PRAGMA src.table_info({table})"))     # an older source has fewer columns
        cur = db.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM src.{table} "
                         "WHERE stream_id = ? AND ts >= ? AND ts <= ?", (stream_id, since, until))
        counts[table] = cur.rowcount
    db.commit()
    db.close()
    return counts


def compare(scratch_db: Path, store: Any, stream_id: str, since: float, until: float, buckets: tuple[int, ...] = BUCKETS,
            resolutions: tuple[int, ...] = RESOLUTIONS) -> list[str]:
    """Differences (empty = identical) between the baseline Store on `scratch_db` and the PostgreSQL adapter for the same rows."""
    from streamscope.store import Store
    ref = Store(scratch_db)
    diffs: list[str] = []

    def check(name: str, a: Any, b: Any) -> None:
        ja, jb = json.dumps(a, separators=(",", ":"), default=str), json.dumps(b, separators=(",", ":"), default=str)
        if ja != jb:
            first = next((i for i, (x, y) in enumerate(zip(ja, jb)) if x != y), min(len(ja), len(jb)))
            diffs.append(f"{name}: differs at byte {first}: sqlite ...{ja[max(0, first - 40):first + 60]} | pg ...{jb[max(0, first - 40):first + 60]}")

    for b in buckets:
        check(f"metric_series b={b}", ref.metric_series(stream_id, since, b, until), store.metric_series(stream_id, since, b, until))
    for b in (1,) + tuple(resolutions):
        check(f"bitrate_series b={b}", ref.bitrate_series(stream_id, since, until, b), store.bitrate_series(stream_id, since, until, b))
    for b in resolutions:
        check(f"pid_rows b={b}", ref.pid_rows(stream_id, since, until, b), store.pid_rows(stream_id, since, until, b))
        check(f"srt_history b={b}", ref.srt_history(stream_id, since, until, b), store.srt_history(stream_id, since, until, b))
    ref.db.close()
    return diffs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--legacy-db", required=True, help="legacy SQLite file (opened mode=ro) or any SQLite with the three tables")
    ap.add_argument("--stream", required=True)
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--until", type=float, default=None, help="end of the window (default: the newest ts of the stream)")
    ap.add_argument("--pg-url", default=os.environ.get("MS_DB_URL", ""), help="default: $MS_DB_URL (never pass a password on a command line)")
    ap.add_argument("--schema", default="msspike", help="scratch schema, created and DROPPED by this command")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    if not args.pg_url:
        print("set MS_DB_URL or --pg-url")
        return 2
    from .partitions import Partitions
    from .store import PgStore
    src = sqlite3.connect(f"file:{args.legacy_db}?mode=ro", uri=True)
    newest = src.execute("SELECT max(ts) FROM metrics WHERE stream_id = ?", (args.stream,)).fetchone()[0]
    src.close()
    if newest is None:
        print(f"no rows for stream {args.stream!r}")
        return 2
    until = args.until or float(newest)
    since = until - args.hours * 3600
    tmp = Path(tempfile.mkdtemp(prefix="spike-")) / "scratch.db"
    counts = copy_rows(args.legacy_db, tmp, args.stream, since, until)
    print(f"sqlite {sqlite3.sqlite_version}; copied {counts}; window {since:.3f}..{until:.3f}")
    # retention is widened for the scratch schema so that old windows get their partitions
    store = PgStore(args.pg_url, args.schema, pool_size=2, raw_retention_hours=int(max(192, (time.time() - since) / 3600 + 24)), retention_days=60)
    store.drop_schema()
    store.migrate()
    try:
        load_ops(store, ops_from_sqlite(tmp))
        diffs = compare(tmp, store, args.stream, since, until)
    finally:
        store.close_pool()
        if not args.keep:
            store.drop_schema()
    for d in diffs:
        print("DIFF", d)
    print("S1/S2:", "PASS (identical bytes)" if not diffs else f"FAIL ({len(diffs)} differences)")
    return 0 if not diffs else 1


if __name__ == "__main__":
    sys.exit(main())
