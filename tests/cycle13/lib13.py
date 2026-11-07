"""In-cluster helpers for the cycle 13 checks (runs in pod si13-drv: probe-worker image, python, nats-py). Prints `PASS:` / `FAIL:` lines.
Input URLs' query strings, passphrases and Secret names are never printed."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from typing import Any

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


async def nats_connect():
    import nats
    return await nats.connect(NATS, name="si13-drv", connect_timeout=3)


async def kv_get(bucket: str, key: str) -> dict[str, Any] | None:
    nc = await nats_connect()
    try:
        kv = await nc.jetstream().key_value(bucket)
        try:
            return json.loads((await kv.get(key)).value)
        except Exception:                                      # noqa: BLE001  (key missing / expired)
            return None
    finally:
        await nc.close()


def run(coro):
    return asyncio.run(coro)


def finish() -> None:
    print(f"-- {os.path.basename(sys.argv[0])}: {PASSED} passed, {FAILED} failed")
    sys.exit(1 if FAILED else 0)
