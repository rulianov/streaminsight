"""In-cluster helpers for the cycle 11 checks (runs in pod si11-drv: source-registry image, python 3.12, streamscope on the path).
Prints `PASS: ...` / `FAIL: ...` lines; the shell side tallies them. Values of input fields (URLs, passphrases) are never printed."""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import re
import statistics
import sys
import time
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from typing import Any

L = os.environ.get("L_URL", "http://legacy-core.streaminsight-ingest.svc.cluster.local")
R = os.environ.get("R_URL", "http://source-registry-api.streaminsight-staging.svc")
G = os.environ.get("G_URL", "http://probe-gateway.streaminsight-staging.svc")
W = os.environ.get("W_URL", "http://192.0.2.105")
FOLLOWER = "http://source-registry-follower.streaminsight-ingest.svc"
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
    if cond:
        ok(msg)
    else:
        bad(f"{msg}" + (f" [{detail}]" if detail else ""))
    return bool(cond)


def info(msg: str) -> None:
    print(msg, flush=True)


@dataclass
class Resp:
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    error: str = ""
    ms: float = 0.0

    def json(self) -> Any:
        return json.loads(self.body)

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


def req(base: str, method: str, path: str, body: bytes | str | dict | list | None = None, headers: dict[str, str] | None = None,
        timeout: float = 60.0, ctype: str | None = None, content_length: int | None = None) -> Resp:
    """One request on a fresh connection; the path is sent exactly as given (no normalisation)."""
    u = urllib.parse.urlsplit(base)
    hdrs = dict(headers or {})
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        ctype = ctype or "application/json"
    elif isinstance(body, str):
        body = body.encode()
    if body is not None:
        hdrs.setdefault("Content-Type", ctype or "application/json")
    t0 = time.perf_counter()
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_accept_encoding=True)
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if content_length is not None:
            conn.putheader("Content-Length", str(content_length))
        elif body is not None or method in ("POST", "PUT", "PATCH"):
            conn.putheader("Content-Length", str(len(body or b"")))
        conn.endheaders()
        if body:
            conn.send(body)
        r = conn.getresponse()
        data = r.read() if method != "HEAD" else b""
        return Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, data, ms=(time.perf_counter() - t0) * 1000)
    except Exception as exc:                                    # noqa: BLE001
        return Resp(0, error=type(exc).__name__, ms=(time.perf_counter() - t0) * 1000)
    finally:
        conn.close()


COMPARE_HEADERS = ("content-type", "content-disposition")


def same(a: Resp, b: Resp) -> tuple[bool, str]:
    """Status + body + Content-Type/Content-Disposition equal."""
    if a.status != b.status or a.error != b.error:
        return False, f"status {a.status}{a.error} vs {b.status}{b.error}"
    for h in COMPARE_HEADERS:
        if a.headers.get(h) != b.headers.get(h):
            return False, f"{h} differs ({a.headers.get(h)!r} vs {b.headers.get(h)!r})"
    if a.body != b.body:
        return False, "body differs: " + short_diff(a.body, b.body)
    return True, ""


def short_diff(a: bytes, b: bytes) -> str:
    try:
        ja, jb = json.loads(a), json.loads(b)
        if isinstance(ja, dict) and isinstance(jb, dict):
            keys = sorted({k for k in set(ja) | set(jb) if ja.get(k) != jb.get(k)})
            return "json keys " + ",".join(keys)
    except ValueError:
        pass
    return f"{len(a)} vs {len(b)} bytes"


def wait_for(fn, timeout: float, every: float = 0.25):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


# ---- legacy / registry input helpers -----------------------------------------------------------------------------------------
def streams_via(base: str) -> list[dict]:
    """The input list as the export reports it (xlsx rows)."""
    return rows_of(req(base, "GET", "/api/inputs/export?format=xlsx").body)


def rows_of(xlsx: bytes) -> list[dict]:
    from streamscope import spreadsheets
    return spreadsheets.read_inputs(xlsx)


def delete_input(sid: str, base: str = L) -> Resp:
    return req(base, "DELETE", "/api/streams/" + sid)


def scratch_ids(base: str = L) -> list[str]:
    """Ids starting with si11- according to /api/status (JSON: works even if a scratch value made the spreadsheet export unreadable)."""
    d = req(base, "GET", "/api/status").json()
    return [s["id"] for s in (d["streams"] if isinstance(d, dict) else d) if str(s["id"]).startswith("si11-")]


def purge_scratch(base: str = L) -> int:
    n = 0
    for sid in scratch_ids(base):
        delete_input(sid, base)
        n += 1
    return n


def metrics_of(url: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in req(url, "GET", "/metrics").text().splitlines():
        if line and not line.startswith("#"):
            name, _, val = line.rpartition(" ")
            try:
                out[name] = float(val)
            except ValueError:
                pass
    return out


def pods_of(service_dns: str) -> list[str]:
    """Pod IPs behind a Service (DNS A records of the headless-less ClusterIP service give only the VIP; use /v1 endpoints list when needed)."""
    import socket
    return sorted({i[4][0] for i in socket.getaddrinfo(service_dns, 80, proto=socket.IPPROTO_TCP)})


def finish() -> int:
    print(f"-- {os.path.basename(sys.argv[0])}: {PASSED} passed, {FAILED} failed", flush=True)
    return 0 if FAILED == 0 else 1
