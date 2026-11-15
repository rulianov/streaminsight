"""G10 load driver: N requests at C concurrency against the SCRATCH alarm-service / metrics-service releases, while pg_stat_activity is read every 0.5 s and grouped by
application_name (`<service>-api` / `-ingest` / `-writer`). Produces the figures tests/cycle14/gates.py G10 evaluates. Runs INSIDE the cluster (collector pod: c14-pg label).

Pure parts (tested): `summarize`. The HTTP and PostgreSQL I/O are small shells around it."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable


RO_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=3000"          # the monitoring session can only read pg_stat_activity


def resolve_once(url: str) -> tuple[str, str]:
    """-> (url with the host replaced by its IP, the original Host header value). The burst must measure the service, not 1,000 cluster-DNS lookups (ndots:5 search
    list, A + AAAA, conntrack races that cost 1-5 s on a busy node)."""
    from urllib.parse import urlsplit, urlunsplit
    import socket
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        ip = socket.getaddrinfo(host, parts.port or 80, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except OSError:
        return url, parts.netloc
    netloc = f"{ip}:{parts.port}" if parts.port else ip
    return urlunsplit(parts._replace(netloc=netloc)), parts.netloc


def fire_detail(url: str, timeout: float = 30.0, host: str | None = None) -> dict[str, Any]:
    """One request on its own connection, timed in three parts: connect, time to the first response byte, total. `handler_ms` / `accept_delay_ms` are the server's own
    figures from the headers X-SI-Handler-Ms / X-SI-Accept-Delay-Ms (metrics-service and alarm-service >= 1.1.2): total - handler is what happened OUTSIDE the handler."""
    import http.client
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    started = time.monotonic()
    out: dict[str, Any] = {"status": 0, "total_s": 0.0, "connect_s": None, "ttfb_s": None, "handler_ms": None, "accept_delay_ms": None}
    conn = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=timeout)
    try:
        conn.connect()
        out["connect_s"] = time.monotonic() - started
        conn.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""), headers={"Host": host or parts.netloc, "Connection": "close"})
        resp = conn.getresponse()
        out["ttfb_s"] = time.monotonic() - started
        resp.read()
        out["status"] = resp.status
        for key, name in (("handler_ms", "X-SI-Handler-Ms"), ("accept_delay_ms", "X-SI-Accept-Delay-Ms")):
            value = resp.getheader(name)
            out[key] = float(value) if value else None
    except Exception:                                   # noqa: BLE001  (timeouts and resets are "hung")
        out["status"] = 0
    finally:
        conn.close()
        out["total_s"] = time.monotonic() - started
    return out


def fire(url: str, timeout: float = 30.0) -> tuple[int, float]:
    d = fire_detail(url, timeout)
    return d["status"], d["total_s"]


def worst_503(details: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """The slowest 503 broken down: connect, first byte, total, the server's handler time and what is left outside it."""
    slow = max((d for d in details if d["status"] == 503), key=lambda d: d["total_s"], default=None)
    if slow is None:
        return None
    handler = slow["handler_ms"]
    return {**{k: (None if v is None else round(v, 3)) for k, v in slow.items() if k != "status"},
            "outside_handler_s": None if handler is None else round(slow["total_s"] - handler / 1000.0, 3)}


def wait_for_min(sample: Callable[[], dict[str, int]], limit: int, max_wait_s: float, poll_s: float = 5.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> tuple[dict[str, int], float | None]:
    """After the burst: poll the per-application connection counts until every application is at or under `limit`, at most `max_wait_s`.
    -> (the last counts, seconds it took, None when `max_wait_s` ran out first). psycopg_pool closes ONE idle connection per max_idle tick (and none on a tick
    during which every connection was in use), so going from the cap to min_size takes up to 3 ticks: one sample at a fixed time cannot tell a pool that is
    slow from one that never shrinks; the time it took can."""
    started = clock()
    counts = sample()
    while max(counts.values(), default=0) > limit:
        if clock() - started >= max_wait_s:
            return counts, None
        sleep(min(poll_s, max(0.0, max_wait_s - (clock() - started))))
        counts = sample()
    return counts, clock() - started


def summarize(results: Iterable[tuple[int, float]], samples: Iterable[dict[str, int]], cap: int, pool_timeout_s: float, concurrency: int, pods: int = 1,
              idle_after: dict[str, int] | None = None, min_size: int = 1) -> dict[str, Any]:
    """results = [(status, seconds)], samples = [{application_name: connections}] taken every 0.5 s during the burst (one release, `pods` pods)."""
    results = list(results)
    peak = max((v for s in samples for v in s.values()), default=0)
    refused = [sec for status, sec in results if status == 503]
    hung = sum(1 for status, sec in results if status == 0 or sec > pool_timeout_s + 10)
    return {"cap": cap, "peak_per_pod": peak / max(1, pods), "requests": len(results), "concurrency": concurrency, "hung": hung,
            "max_503_s": max(refused, default=0.0), "pool_timeout_s": pool_timeout_s, "count_503": len(refused),
            "idle_returns_to_min": (idle_after is not None and max(idle_after.values(), default=0) <= min_size * max(1, pods)) if idle_after is not None else None}


def pg_counts(pg_url: str, app_like: str) -> dict[str, int]:                        # pragma: no cover (needs PostgreSQL)
    import psycopg
    with psycopg.connect(pg_url, autocommit=True, connect_timeout=5, options=RO_OPTIONS, application_name="c14-pgcaps-ro") as conn:
        rows = conn.execute("SELECT application_name, count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND application_name LIKE %s GROUP BY 1", (app_like,)).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def pg_total(pg_url: str) -> int:                                                  # pragma: no cover (needs PostgreSQL)
    """Every client backend of the server (all roles): the G10 'server total peak' (< 65)."""
    import psycopg
    with psycopg.connect(pg_url, autocommit=True, connect_timeout=5, options=RO_OPTIONS, application_name="c14-pgcaps-ro") as conn:
        return int(conn.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND pid <> pg_backend_pid()").fetchone()[0])


def run(base_url: str, paths: list[str], pg_url: str, app_like: str, cap: int, pool_timeout_s: float, requests: int = 1000, concurrency: int = 40, pods: int = 1,
        idle_wait_s: float = 150.0, sampler: Callable[[], dict[str, int]] | None = None, total: Callable[[], int] | None = None) -> dict[str, Any]:       # pragma: no cover (cluster)
    sample = sampler or (lambda: pg_counts(pg_url, app_like))
    count_all = total or (lambda: pg_total(pg_url))
    samples: list[dict[str, int]] = []
    totals: list[int] = []
    stop = threading.Event()

    def watch() -> None:
        while not stop.is_set():
            samples.append(sample())
            totals.append(count_all())
            time.sleep(0.5)
    t = threading.Thread(target=watch, daemon=True)
    t.start()
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        ip_url, host = resolve_once(base_url)
        details = list(ex.map(lambda i: fire_detail(ip_url + paths[i % len(paths)], host=host), range(requests)))
    results = [(d["status"], d["total_s"]) for d in details]
    stop.set()
    t.join()
    # the pool shrinks back to min_size by ONE connection per max_idle tick: poll up to idle_wait_s instead of one sample at a fixed time (same pass criterion)
    idle_after, took = wait_for_min(sample, 1 * max(1, pods), idle_wait_s)
    out = summarize(results, samples, cap, pool_timeout_s, concurrency, pods, idle_after=idle_after)
    out["idle_seconds_to_min"] = None if took is None else round(took, 1)
    out["worst_503"] = worst_503(details)
    out["status_counts"] = {str(s): sum(1 for r, _ in results if r == s) for s in sorted({r for r, _ in results})}
    out["server_total_peak"] = max(totals, default=None)
    return out


def main(argv: list[str]) -> int:                           # pragma: no cover
    import argparse
    ap = argparse.ArgumentParser(prog="pgcaps")
    ap.add_argument("--url", required=True)
    ap.add_argument("--paths", required=True, help="comma separated request paths")
    ap.add_argument("--pg-url", default=os.environ.get("C14_PG_URL"), help="read-only monitoring URI (a pg_monitor role); default: env C14_PG_URL (the collector pod gets it from collector.pgMonitorSecret)")
    ap.add_argument("--app-like", required=True)
    ap.add_argument("--cap", type=int, required=True)
    ap.add_argument("--pool-timeout", type=float, default=5.0)
    ap.add_argument("--requests", type=int, default=1000)
    ap.add_argument("--concurrency", type=int, default=40)
    ap.add_argument("--pods", type=int, default=1)
    a = ap.parse_args(argv)
    if not a.pg_url:
        print("pgcaps: no --pg-url and C14_PG_URL is not set (collector.pgMonitorSecret)", file=sys.stderr)
        return 2
    print(json.dumps(run(a.url, a.paths.split(","), a.pg_url, a.app_like, a.cap, a.pool_timeout, a.requests, a.concurrency, a.pods)))
    return 0
