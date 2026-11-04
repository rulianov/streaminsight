"""Hourly soak record (design 8.4). Runs in the CronJob `cycle7-soak` (alarm-service image, namespace streaminsight-staging) and ad hoc (`d_soak.py --hour-end <epoch>`).
Compares the previous CLOSED hour [start, end) of legacy-core (GET /api/alarms/list: read-only) with the alarm-service database, and records bridge / ingest health.
The record goes to ConfigMap cycle7-soak-results under key h-<end epoch> through the Kubernetes API (ServiceAccount si7-soak, Role: patch that one ConfigMap)."""
import argparse
import asyncio
import json
import os
import ssl
import sys
import time
import urllib.request
from collections import Counter

sys.path.insert(0, "/work")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib7 import B, L, P, http_req, jget, pct, pg

ap = argparse.ArgumentParser()
ap.add_argument("--hour-end", type=float, default=0)
ap.add_argument("--no-store", action="store_true")
args = ap.parse_args()
now = time.time()
end = args.hour_end or int(now // 3600) * 3600
for _ in range(30):                       # wait until the service is current
    b = jget(B, "/status")[1] or {}
    s = jget(P, "/v1/alarms/stats")[1] or {}
    if b.get("lag_s", 99) < 2 and (s.get("ingest_lag_s") or 0) < 2:
        break
    time.sleep(2)
wst = b.get("window_start_ts") or s.get("window_start_ts") or 0
start = max(end - 3600, wst)
rec = {"hour_start": start, "hour_end": end, "recorded_at": time.time(), "window_start_ts": wst}
if start >= end:
    rec["skipped"] = "hour entirely before the bridge window"
else:
    u = end - 1e-6
    sl, lst = jget(L, f"/api/alarms/list?since={start}&until={u}&limit=10000")
    c = pg()
    c.execute("SET default_transaction_read_only = on")
    prow = c.execute("SELECT id, ts, stream_id, priority, code, pid, extract(epoch from received_at) - ts FROM alarms WHERE ts >= %s AND ts <= %s", (start, u)).fetchall()
    rec["rows_L"], rec["rows_P"] = len(lst or []), len(prow)
    truncated = len(lst or []) >= 10000
    rec["list_truncated"] = truncated
    if not truncated and lst is not None:
        gl = Counter((r["stream_id"], r["code"], r["priority"]) for r in lst)
        gp = Counter((r[2], r[4], r[3]) for r in prow)
        rec["groups"] = len(gl)
        rec["counts_equal"] = gl == gp
        rec["idts_equal"] = {(r["id"], r["ts"]) for r in lst} == {(r[0], r[1]) for r in prow}
        rec["code_mix"] = dict(Counter(r["code"] for r in lst).most_common(6))
    else:
        ss, summ = jget(L, f"/api/alarms/summary?since={start}&until={u}")
        gl = Counter()
        for r in (summ or {}).get("rows", []):
            gl[(r["stream_id"], r["code"])] += r["count"]
        gp = Counter((r[2], r[4]) for r in prow)
        rec["counts_equal"] = gl == gp
        rec["idts_equal"] = None
    d = [r[6] for r in prow]
    if d:
        rec["recv_minus_ts"] = {"p50": pct(d, .5), "p99": pct(d, .99), "max": max(d), "n": len(d)}
    rec["dups_natural_key"] = c.execute("SELECT count(*) FROM (SELECT 1 FROM alarms WHERE ts >= %s AND ts <= %s GROUP BY stream_id, ts, code, pid HAVING count(*) > 1) x", (start, u)).fetchone()[0]
rec["bridge"] = {k: b.get(k) for k in ("lag_s", "tail_resets_total", "published_total", "sync_published_total", "cursor_id", "legacy_max_id", "last_error")}
rec["service"] = {k: s.get(k) for k in ("rows", "legacy_rows", "ingest_lag_s", "ingest_lag_messages", "mismatched_blocks", "last_antientropy_at", "last_seq")}
try:
    import nats

    async def ev():
        nc = await nats.connect(os.environ.get("SI7_NATS", "nats://nats.streaminsight-data.svc:4222"), connect_timeout=5)
        si = await nc.jetstream().stream_info("EVENTS")
        await nc.close()
        return {"messages": si.state.messages, "bytes": si.state.bytes, "last_seq": si.state.last_seq}
    rec["events_stream"] = asyncio.run(ev())
except Exception as exc:                  # noqa: BLE001
    rec["events_stream"] = {"error": repr(exc)}
ok_ = rec.get("skipped") or (rec.get("counts_equal") and rec.get("idts_equal") in (True, None) and rec.get("dups_natural_key") == 0)
rec["pass"] = bool(ok_)
print(json.dumps(rec))
if not args.no_store and os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token"):
    tok = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read()
    ns = open("/var/run/secrets/kubernetes.io/serviceaccount/namespace").read()
    body = json.dumps({"data": {f"h-{int(end)}": json.dumps(rec)}}).encode()
    req = urllib.request.Request(f"https://kubernetes.default.svc/api/v1/namespaces/{ns}/configmaps/cycle7-soak-results", data=body, method="PATCH",
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/merge-patch+json"})
    ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    print("stored:", urllib.request.urlopen(req, context=ctx, timeout=20).status)
sys.exit(0)
