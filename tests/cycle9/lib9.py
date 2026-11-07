"""Shared helpers for the in-cluster cycle 9 scripts (run inside si9-drv / si9-sqll with `python /work/<script>`).
   L = legacy-core   P = metrics-service-api   B = legacy-bridge-metrics   (cluster Services; the route is OFF, nothing goes through the gateway)
   The writer has no Service: its pod IP is looked up by the shell scripts and passed in SI9_WRITER (host:8080)."""
import http.client
import json
import os
import sys
import time

sys.path.insert(0, "/work")
L = ("legacy-core.streaminsight-ingest.svc.cluster.local", 80)
P = ("metrics-service-api.streaminsight-staging.svc.cluster.local", 80)
B = ("legacy-bridge-metrics.streaminsight-ingest.svc.cluster.local", 80)
PG = ("probe-gateway.streaminsight-staging.svc.cluster.local", 80)
NATS_URL = os.environ.get("SI9_NATS", "nats://nats.streaminsight-data.svc:4222")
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


def target(spec):
    """'host:port' or a (host, port) tuple."""
    if isinstance(spec, tuple):
        return spec
    host, _, port = spec.partition(":")
    return host, int(port or 80)


def http_req(tgt, path, method="GET", body=None, headers=None, timeout=60):
    """-> (status, {lower-case header: value}, body bytes, seconds). Status 0 on a connection error (body = error text)."""
    host, port = target(tgt)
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


def jget(tgt, path, method="GET", body=None, **kw):
    s, h, b, t = http_req(tgt, path, method, body, **kw)
    try:
        return s, json.loads(b)
    except Exception:                            # noqa: BLE001
        return s, None


def pg(schema="public"):
    import psycopg
    c = psycopg.connect(os.environ["MS_DB_URL"], autocommit=True)
    if schema != "public":
        c.execute(f'SET search_path TO "{schema}"')
    return c


def pct(vals, q):
    if not vals:
        return 0.0
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def prom(text, name):
    """Sum of the samples of a metric name (all label sets) in Prometheus text."""
    total, found = 0.0, False
    for line in text.splitlines():
        if line.startswith(name) and not line.startswith("#") and (len(line) == len(name) or line[len(name)] in " {"):
            total += float(line.split()[-1])
            found = True
    return total if found else None


def hist_quantile(text, name, q):
    """Upper bucket bound that holds the q-quantile of a histogram rendered by metrics_service.metrics (le buckets are cumulative)."""
    buckets, count = [], 0.0
    for line in text.splitlines():
        if line.startswith(name + "_bucket{") and 'le="+Inf"' not in line:
            le = float(line.split('le="')[1].split('"')[0])
            buckets.append((le, float(line.split()[-1])))
        elif line.startswith(name + "_count "):
            count = float(line.split()[-1])
    for le, n in sorted(buckets):
        if count and n >= q * count:
            return le
    return float("inf") if count else 0.0


def finish():
    print(f"-- {os.path.basename(sys.argv[0])}: {PASSN} passed, {FAILN} failed", flush=True)
    sys.exit(0 if FAILN == 0 else 1)
