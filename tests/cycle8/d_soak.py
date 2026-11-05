"""Hourly soak record (design 10.5). Runs in the CronJob `cycle8-soak` (scte35-service image, namespace streaminsight-staging) and ad hoc (`d_soak.py --hour-end <epoch>`).
Compares the previous CLOSED hour [start, end) of legacy-core (GET /api/scte35: read-only) with the scte35-service database (legacy-origin rows), and records bridge / ingest health.
The record goes to ConfigMap cycle8-soak-results under key h-<end epoch> through the Kubernetes API (ServiceAccount si8-soak, Role: get/patch that one ConfigMap)."""
import argparse
import asyncio
import hashlib
import json
import os
import ssl
import sys
import time
import urllib.request
from collections import Counter

sys.path.insert(0, "/work")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib8 import B, L, P, http_req, jget, pct, pg

ap = argparse.ArgumentParser()
ap.add_argument("--hour-end", type=float, default=0)
ap.add_argument("--no-store", action="store_true")
args = ap.parse_args()
now = time.time()
end = args.hour_end or int(now // 3600) * 3600
b, s = {}, {}
for _ in range(30):                       # wait until the service is current
    b = jget(B, "/status")[1] or {}
    s = jget(P, "/v1/scte35/stats")[1] or {}
    if b.get("lag_s", 99) < 2 and (b.get("cursor_id") or 0) >= (b.get("legacy_max_id") or 0) and (s.get("ingest_lag_s") or 0) < 2 and not s.get("ingest_status_stale"):
        break
    time.sleep(2)
wst = b.get("window_start_ts") or s.get("window_start_ts") or 0
# fix release restart of the soak: the window starts at SOAK_WINDOW_START (epoch, set by 15-soak-install.sh after the redeploy and the purge), never earlier than the bridge window
wst = max(wst, float(os.environ.get("SOAK_WINDOW_START") or 0))
start = max(end - 3600, wst)
rec = {"hour_start": start, "hour_end": end, "recorded_at": time.time(), "window_start_ts": wst}
if start >= end:
    rec["skipped"] = "hour entirely before the bridge window"
else:
    u = end - 1e-6
    sl, lst = jget(L, f"/api/scte35?since={start}&until={u}&limit=10000")
    c = pg()
    c.execute("SET default_transaction_read_only = on")
    prow = c.execute("SELECT id, ts, stream_id, command, event_id, pts_time, data, extract(epoch from received_at) - ts, kind FROM scte35 "
                     "WHERE origin = 'legacy' AND ts >= %s AND ts <= %s", (start, u)).fetchall()
    nat = c.execute("SELECT count(*) FROM scte35 WHERE origin <> 'legacy' AND ts >= %s AND ts <= %s", (start, u)).fetchone()[0]
    rec["rows_L"], rec["rows_P"], rec["native_in_hour"] = len(lst or []), len(prow), nat
    truncated = len(lst or []) >= 10000
    rec["list_truncated"] = truncated
    if lst is not None and not truncated:
        gl = Counter((r["stream_id"], r["command"]) for r in lst)
        gp = Counter((r[2], r[3]) for r in prow)
        rec["groups"] = len(gl)
        rec["counts_equal"] = gl == gp
        rec["idts_equal"] = {(r["id"], r["ts"]) for r in lst} == {(r[0], r[1]) for r in prow}
        pd = {r[0]: r for r in prow}
        rec["columns_equal"] = all(r["id"] in pd and (r["command"], r["event_id"], r["pts_time"]) == (pd[r["id"]][3], pd[r["id"]][4], pd[r["id"]][5]) for r in lst)
        rec["data_equal"] = all(r["id"] in pd and hashlib.sha256(json.dumps(r["data"]).encode()).hexdigest() == hashlib.sha256(pd[r["id"]][6].encode()).hexdigest() for r in lst)
        rec["cmd_mix"] = dict(Counter(r["command"] for r in lst))
        # byte-level list parity for this closed hour (only meaningful when no native row falls into the hour)
        if nat == 0:
            s1, h1, b1, _ = http_req(L, f"/api/scte35?since={start}&until={u}&limit=2000")
            s2, h2, b2, _ = http_req(P, f"/api/scte35?since={start}&until={u}&limit=2000")
            rec["list_bytes_equal"] = (s1 == s2 == 200 and b1 == b2)
        else:
            rec["list_bytes_equal"] = None
    else:
        rec["counts_equal"], rec["idts_equal"], rec["columns_equal"], rec["data_equal"], rec["list_bytes_equal"] = None, None, None, None, None
    d = [r[7] for r in prow if r[8] == "live"]
    if d:
        rec["recv_minus_ts"] = {"p50": pct(d, .5), "p99": pct(d, .99), "max": max(d), "n": len(d)}
    rec["dups_natural_key"] = c.execute("SELECT count(*) FROM (SELECT 1 FROM scte35 WHERE origin='legacy' AND ts >= %s AND ts <= %s GROUP BY stream_id, ts, data HAVING count(*) > 1) x", (start, u)).fetchone()[0]
rec["bridge"] = {k: b.get(k) for k in ("lag_s", "tail_resets_total", "published_total", "sync_published_total", "cursor_id", "legacy_max_id", "last_error")}
rec["service"] = {k: s.get(k) for k in ("rows", "legacy_rows", "native_rows", "ingest_lag_s", "ingest_lag_messages", "mismatched_blocks", "last_antientropy_at", "last_seq", "native_gap_messages")}
try:
    import nats

    async def ev():
        nc = await nats.connect(os.environ.get("SI8_NATS", "nats://nats.streaminsight-data.svc:4222"), connect_timeout=5)
        si = await nc.jetstream().stream_info("EVENTS")
        await nc.close()
        return {"messages": si.state.messages, "bytes": si.state.bytes, "last_seq": si.state.last_seq}
    rec["events_stream"] = asyncio.run(ev())
except Exception as exc:                  # noqa: BLE001
    rec["events_stream"] = {"error": repr(exc)}
ok_ = rec.get("skipped") or (rec.get("counts_equal") in (True, None) and rec.get("idts_equal") in (True, None) and rec.get("columns_equal") in (True, None)
                             and rec.get("data_equal") in (True, None) and rec.get("list_bytes_equal") in (True, None) and rec.get("dups_natural_key") == 0)
rec["pass"] = bool(ok_)
print(json.dumps(rec))
if not args.no_store and os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token"):
    tok = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read()
    ns = open("/var/run/secrets/kubernetes.io/serviceaccount/namespace").read()
    body = json.dumps({"data": {f"h-{int(end)}": json.dumps(rec)}}).encode()
    req = urllib.request.Request(f"https://kubernetes.default.svc/api/v1/namespaces/{ns}/configmaps/cycle8-soak-results", data=body, method="PATCH",
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/merge-patch+json"})
    ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    print("stored:", urllib.request.urlopen(req, context=ctx, timeout=20).status)
sys.exit(0)
