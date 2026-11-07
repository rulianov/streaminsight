"""Test helpers: a scratch PostgreSQL schema per test class, deterministic legacy data written by the REAL baseline Store, and a loader that
turns the SQLite rows into the ops the bridge+decoder would produce. Floats are multiples of 1/64 so that every summation algorithm
(SQLite 3.43 compensated, SQLite 3.40 plain, PostgreSQL plain) is exact: byte parity then proves the SQL, not the arithmetic order.
The order question itself is spike S1 (tests/test_spike_s1.py and tests/cycle9/s1_float_order.py)."""
from __future__ import annotations

import os
import random
import time
import uuid
from pathlib import Path
from typing import Any

from metrics_service import log as ms_log
from metrics_service import schema as S
from metrics_service.applier import Applier
from metrics_service.partitions import Partitions
from metrics_service.spike import load_ops, ops_from_sqlite  # noqa: F401  (re-exported for the tests)
from metrics_service.store import PgStore

ms_log.QUIET = True
PG_URL = os.environ.get("MS_TEST_DB_URL")
NETWORK = S.NETWORK_COLUMNS


def scratch_store(**kw: Any) -> PgStore:
    store = PgStore(PG_URL or "", "test_" + uuid.uuid4().hex[:10], pool_size=2, **kw)
    store.migrate()
    return store


def partitions_for(store: PgStore, clock: Any = time.time) -> Partitions:
    return Partitions(store, store.raw_retention_hours, store.retention_days, store.ahead_hours, store.ahead_days, clock)


def exact(rng: random.Random, hi: int = 600_000) -> float:
    return rng.randrange(0, hi) / 64.0


def make_legacy(path: Path, base: float, seconds: int = 3 * 3600, streams: tuple[str, ...] = ("A", "B"), srt_stream: str = "SRT1",
                seed: int = 7) -> dict[str, Any]:
    """Rows at 1 Hz from `base` for `seconds`, written through streamscope.store.Store (metric, pid_metrics, srt_metric)."""
    from streamscope.store import Store
    rng = random.Random(seed)
    store = Store(path)
    store.db.execute("PRAGMA synchronous=OFF")
    ids = list(streams) + [srt_stream]
    for idx, sid in enumerate(ids):
        for i in range(seconds):
            ts = base + i + 0.0007 * (idx + 1) + (0.0 if i % 5 else 0.01)       # distinct per stream (ties across streams have no defined order)
            if i % 997 == 996:
                continue                                                       # gaps
            net = {c: (exact(rng, 4000) if rng.random() < 0.9 else None) for c in NETWORK}
            net["receiver_rss_bytes"] = float(rng.randrange(10 ** 6, 10 ** 7))
            store.metric(sid, {"sampled_at": ts, "bitrate_bps": exact(rng) if i % 301 else 0.0, "packets": rng.randrange(0, 10 ** 6),
                               "cc_errors": rng.randrange(0, 5), "tei_errors": 0, "sync_errors": rng.randrange(0, 2), "rtp_loss": 0,
                               "pcr_interval_max_ms": exact(rng, 4000), "network": net})
            if sid == srt_stream:
                connected = i % 701 > 5
                store.srt_metric(sid, {"connected": connected, "stale": i % 1009 == 1008, "t": ts, "rtt_ms": exact(rng, 4000) if rng.random() < 0.95 else None,
                                       "buffer_ms": exact(rng, 8000), "latency_ms": 120.0, "rate_mbps": exact(rng, 640),
                                       "packetsUnique": rng.randrange(0, 2000), "packetsLost": rng.randrange(0, 3),
                                       "packetsDropped": rng.randrange(0, 2), "packetsRetransmitted": rng.randrange(0, 4), "packetsBelated": 0})
        for m in range(1, seconds // 60):
            store.pid_metrics(sid, base + 60 * m + 0.25, {pid: exact(rng, 60000) for pid in (0, 256, 257, 4096, 8191, 5000 + m % 7)})
    store.db.commit()
    store.db.close()
    return {"ids": ids, "srt": srt_stream, "base": base, "seconds": seconds}


def load(store: PgStore, ops: list[dict[str, Any]], chunk: int = 1000, clock: Any = time.time) -> Applier:
    return load_ops(store, ops, chunk, clock)
