"""In-cluster helpers for the cycle 12 checks (runs in pod si12-drv: probe-worker image, python, nats-py, streamscope). Prints `PASS:` / `FAIL:` lines.
Values of input URLs' query strings and passphrases are never printed."""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import statistics
import sys
import time
import urllib.parse
from typing import Any

L = os.environ.get("L_URL", "http://legacy-core.streaminsight-ingest.svc.cluster.local")
G = os.environ.get("G_URL", "http://probe-gateway.streaminsight-staging.svc")
NATS = os.environ.get("NATS_URL", "nats://nats.streaminsight-data.svc:4222")
PASSED = FAILED = 0


def ok(msg: str) -> None:
    global PASSED
    PASSED += 1
    print(f"PASS: {msg}", flush=True)


def bad(msg: str) -> None:
    global FAILED
    FAILED += 1
    print(f"FAIL: {msg}", flush=True)


def check(msg: str, cond: Any, detail: str = "") -> bool:
    ok(msg) if cond else bad(msg + (f" [{detail}]" if detail else ""))
    return bool(cond)


def info(msg: str) -> None:
    print(msg, flush=True)


def http_get(base: str, path: str, timeout: float = 20.0, headers: dict | None = None, method: str = "GET", body: bytes | None = None):
    u = urllib.parse.urlsplit(base)
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    t0 = time.perf_counter()
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data, (time.perf_counter() - t0) * 1000
    except Exception as exc:  # noqa: BLE001
        return 0, {}, str(exc).encode(), (time.perf_counter() - t0) * 1000
    finally:
        c.close()


def jget(base: str, path: str, **kw):
    s, h, d, ms = http_get(base, path, **kw)
    try:
        return s, json.loads(d), ms
    except Exception:  # noqa: BLE001
        return s, None, ms


async def nats_connect():
    import nats
    return await nats.connect(NATS, connect_timeout=5, max_reconnect_attempts=2)


async def kv_get_all(bucket: str = "SOURCE_STATE_SHADOW") -> dict[str, dict]:
    nc = await nats_connect()
    try:
        js = nc.jetstream()
        kv = await js.key_value(bucket)
        out = {}
        for key in await kv.keys():
            e = await kv.get(key)
            out[key] = {"value": json.loads(e.value), "revision": e.revision}
        return out
    finally:
        await nc.close()


def run(coro):
    return asyncio.run(coro)


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return float("nan")
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))]


def finish() -> None:
    print(f"-- {os.path.basename(sys.argv[0])}: {PASSED} passed, {FAILED} failed", flush=True)
    sys.exit(1 if FAILED else 0)
