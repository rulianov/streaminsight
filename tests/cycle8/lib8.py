"""Shared helpers for the in-cluster cycle 8 scripts (run inside si8-drv / si8-sqll with `python /work/<script>`).
   L = legacy-core   P = scte35-service-api   B = legacy-bridge-scte35   TA = ts-analysis-api   (all cluster Services; never the gateway, the route is OFF)."""
import http.client
import json
import os
import sys
import time

sys.path.insert(0, "/work")
L = ("legacy-core.streaminsight-ingest.svc.cluster.local", 80)
P = ("scte35-service-api.streaminsight-staging.svc.cluster.local", 80)
B = ("legacy-bridge-scte35.streaminsight-ingest.svc.cluster.local", 80)
BA = ("legacy-bridge.streaminsight-ingest.svc.cluster.local", 80)       # alarm bridge: read-only observation only
TA = ("ts-analysis-api.streaminsight-ingest.svc.cluster.local", 80)
NATS_URL = os.environ.get("SI8_NATS", "nats://nats.streaminsight-data.svc:4222")
PASSN = FAILN = 0


def ok(msg):
    global PASSN
    PASSN += 1
    print("PASS:", msg, flush=True)


def bad(msg):
    global FAILN
    FAILN += 1
    print("FAIL:", msg, flush=True)


def check(cond, msg, detail=""):
    (ok if cond else bad)(msg + ("" if cond or not detail else f"  [{detail}]"))
    return bool(cond)


def http_req(target, path, method="GET", body=None, headers=None, timeout=60):
    """-> (status, {lower-case header: value}, body bytes, seconds). Status 0 on a connection error (body = error text)."""
    host, port = target
    t0 = time.time()
    try:
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        hd = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, hd, data, time.time() - t0
    except Exception as exc:                     # noqa: BLE001
        return 0, {}, repr(exc).encode(), time.time() - t0


def jget(target, path, method="GET", body=None, **kw):
    s, h, b, t = http_req(target, path, method, body, **kw)
    try:
        return s, json.loads(b)
    except Exception:                            # noqa: BLE001
        return s, None


def pg(schema="public"):
    import psycopg
    c = psycopg.connect(os.environ["SC_DB_URL"], autocommit=True)
    if schema != "public":
        c.execute(f"SET search_path TO {schema}")
    return c


def pct(vals, q):
    if not vals:
        return 0.0
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def finish():
    print(f"-- {os.path.basename(sys.argv[0])}: {PASSN} passed, {FAILN} failed", flush=True)
    sys.exit(0 if FAILN == 0 else 1)
