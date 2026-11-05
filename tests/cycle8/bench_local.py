#!/usr/bin/env python3
"""Local latency benchmark of the scte35-service API against the monolith's own handler (SQLite Store) on IDENTICAL rows (finding F10).

    SC_TEST_DB_URL=postgresql://... PYTHONPATH=services/scte35-service/src python tests/cycle8/bench_local.py [--rows 240] [--n 200] [--stages]

Both servers run in this process (ThreadingHTTPServer on 127.0.0.1), one fresh HTTP connection per request like curl/urllib in the cluster
tests, alternating L and P requests. Prints p50/p95 per query and the P/L ratio, checks the bodies are byte-identical, and with --stages
prints a per-stage profile of the P path (connection acquisition, SQL, row to dict, JSON encode). Local numbers (loopback, Unix-socket
PostgreSQL, no TLS or SCRAM) are NOT cluster numbers; the TCP+auth connect that the fix removes costs more in the cluster.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import statistics
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "scte35-service"))
sys.path.insert(0, str(ROOT / "services" / "scte35-service" / "src"))

import tests.helpers as helpers  # noqa: E402
from tests.helpers import sample_event  # noqa: E402


def seed(rows: int, pad: int) -> list[tuple[str, dict]]:
    from tests.test_handlers_match_legacy import STREAMS
    rng = random.Random(5)
    base = time.time() - 3000
    out = []
    for i in range(rows):
        event = sample_event(base + i * 1.5, rng, pid=rng.choice([1010, 1011, 500]))
        event["raw_hex"] = "".join(rng.choice("0123456789abcdef") for _ in range(pad))     # a row about as large as the live ones (~2.3 KB)
        event["descriptors"] = [{**d, "note": "avail é \"q\""} for d in event["descriptors"]]
        out.append((rng.choice(STREAMS), event))
    return out


def fetch(port: int, path: str) -> tuple[float, int, bytes]:
    t = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return time.perf_counter() - t, resp.status, body


def pct(v: list[float], p: float) -> float:
    v = sorted(v)
    return v[min(len(v) - 1, int(round(p * (len(v) - 1))))]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=240)
    ap.add_argument("--pad", type=int, default=1500)
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--stages", action="store_true")
    ap.add_argument("--pool", type=int, default=None, help="1.0.2 only: pool size of the read connections (0 = a connection per request)")
    ap.add_argument("--cache-mb", type=float, default=None, help="1.0.2 only: row encode memo size (0 = off)")
    ap.add_argument("--json", action="store_true", help="also print one JSON line with the numbers")
    a = ap.parse_args()
    if not os.environ.get("SC_TEST_DB_URL"):
        print("set SC_TEST_DB_URL", file=sys.stderr)
        return 2
    from tests.test_handlers_match_legacy import Pair
    pair = Pair(seed(a.rows, a.pad))
    if a.pool is not None:
        pair.store.pool_size = a.pool
    if a.cache_mb is not None:
        from scte35_service.store import EncodeCache
        pair.store.encode_cache = EncodeCache(int(a.cache_mb * 1024 * 1024))
    until = time.time() + 30
    paths = {"Q2 since=1 until=fixed limit=2000": f"/api/scte35?since=1&until={until}&limit=2000", "facets": "/api/scte35/facets",
             "Q2 limit=2000": "/api/scte35?limit=2000"}
    result = {}

    def ms(v: list[float], p: float) -> float:
        return pct(v, p) * 1000

    try:
        for name, path in paths.items():
            for _ in range(10):                      # warm up both sides
                fetch(pair.lport, path)
                fetch(pair.pport, path)
            tl, tp = [], []
            for _ in range(a.n):
                tl.append(fetch(pair.lport, path)[0])
                tp.append(fetch(pair.pport, path)[0])
            _, sl, bl = fetch(pair.lport, path)
            _, sp, bp = fetch(pair.pport, path)
            print(f"{name:36s} L p50 {ms(tl, .5):6.2f} p95 {ms(tl, .95):6.2f} | P p50 {ms(tp, .5):6.2f} p95 {ms(tp, .95):6.2f} ms | "
                  f"P/L p50 {pct(tp, .5) / pct(tl, .5):.2f} p95 {pct(tp, .95) / pct(tl, .95):.2f} | {len(bp)} B identical={bl == bp and sl == sp}")
            result[name] = {"L_p50": ms(tl, .5), "L_p95": ms(tl, .95), "P_p50": ms(tp, .5), "P_p95": ms(tp, .95), "bytes": len(bp),
                            "identical": bl == bp}
        if a.stages:
            stages(pair, paths, a.n)
        if a.json:
            print(json.dumps(result))
    finally:
        pair.close()
    return 0


def stages(pair, paths: dict[str, str], n: int) -> None:
    """Per-stage mean time (ms) of the P path, measured in-process by wrapping the pieces (the wrappers add microseconds)."""
    acc: dict[str, float] = {}

    def timed(label, fn):
        def inner(*args, **kw):
            t = time.perf_counter()
            try:
                return fn(*args, **kw)
            finally:
                acc[label] = acc.get(label, 0.0) + time.perf_counter() - t
        return inner

    ps = pair.store
    orig_conn = ps._conn

    @contextmanager
    def conn_wrapper():
        t = time.perf_counter()
        cm = orig_conn()
        c = cm.__enter__()
        acc["connection acquire"] = acc.get("connection acquire", 0.0) + time.perf_counter() - t
        t2 = time.perf_counter()
        try:
            yield c
        finally:
            acc["in connection (SQL + fetch)"] = acc.get("in connection (SQL + fetch)", 0.0) + time.perf_counter() - t2
            t3 = time.perf_counter()
            cm.__exit__(None, None, None)
            acc["connection release"] = acc.get("connection release", 0.0) + time.perf_counter() - t3

    if hasattr(ps, "_read"):                           # 1.0.2: pooled reads; acquire = _read total - time inside the callback
        orig_read = ps._read

        def read_wrapper(fn):
            def inner(conn):
                t = time.perf_counter()
                try:
                    return fn(conn)
                finally:
                    acc["SQL + fetch"] = acc.get("SQL + fetch", 0.0) + time.perf_counter() - t
            t0 = time.perf_counter()
            try:
                return orig_read(inner)
            finally:
                acc["_read total"] = acc.get("_read total", 0.0) + time.perf_counter() - t0
        ps._read = read_wrapper
    else:
        ps._conn = conn_wrapper
    for attr, label in (("_post_filter", "row->dict + json.loads"), ("_pid_label_facets", "facets python (loads + Counter)"),
                        ("_encode_rows", "row->bytes encode")):
        if hasattr(ps, attr):
            setattr(ps, attr, timed(label, getattr(ps, attr)))
    orig_dumps = json.dumps
    json.dumps = timed("json.dumps", orig_dumps)           # ApiHandler._json resolves json.dumps at call time
    try:
        for name, path in paths.items():
            acc.clear()
            total = [fetch(pair.pport, path)[0] for _ in range(n)]
            print(f"  stages [{name}] mean total {statistics.mean(total) * 1000:.2f} ms: " +
                  ", ".join(f"{k} {v / n * 1000:.2f}" for k, v in sorted(acc.items())))
    finally:
        json.dumps = orig_dumps
        ps._conn = orig_conn
        if hasattr(ps, "_read"):
            ps._read = orig_read


if __name__ == "__main__":
    sys.exit(main())
