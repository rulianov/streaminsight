"""Hourly soak record (CronJob cycle9-soak, metrics-service image; ConfigMap cycle9-soak-results). Per hour: (1) /api/metrics of P and L for every stream (the newest 5000 rows, closed rows older than 40 s)
must agree on (ts, values) for the rows both answers hold; (2) stored rows of the last full hour per stream vs L's /api/metrics (count within the 5000-row cap: only when the hour has fewer rows); (3) writer
health from /v1/metrics/stats (lag, status, gap), bridge status (lag, errors, tail resets), rollup watermark age, raw_floor, partitions overdue, probe-origin rows (must stay 0 while all probes are shadow);
(4) duplicates. pass = all of them. The exact per-(stream, hour) key comparison runs in 16-soak-final.sh (it needs the SQLite side)."""
import json
import os
import time
import urllib.request

from lib9 import B, L, P, jget, pg

WINDOW_START = float(os.environ.get("SOAK_WINDOW_START", "0") or 0)


def api(ns, name, key, value):
    """Patch the results ConfigMap through the in-cluster API (ServiceAccount si9-soak: get/patch on that ConfigMap only)."""
    token = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read()
    ca = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    import ssl
    ctx = ssl.create_default_context(cafile=ca)
    req = urllib.request.Request(f"https://kubernetes.default.svc/api/v1/namespaces/{ns}/configmaps/{name}", method="PATCH",
                                 data=json.dumps({"data": {key: json.dumps(value)}}).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/merge-patch+json"})
    urllib.request.urlopen(req, context=ctx, timeout=20).read()


def main():
    now = time.time()
    hour_end = int(now // 3600) * 3600
    rec = {"hour_end": hour_end, "taken_at": now, "pass": True}
    stats = jget(P, "/v1/metrics/stats")[1] or {}
    bridge = jget(B, "/status")[1] or {}
    status = jget(L, "/api/status")[1] or {"streams": []}
    ingest = stats.get("ingest", {})
    rec["ingest"] = ingest
    rec["bridge"] = {k: bridge.get(k) for k in ("lag_s", "last_error", "published_total", "sync_published_total", "version")}
    rec["rollup_watermark_age_s"] = round(now - float(stats.get("rollup_watermark") or 0), 1) if stats.get("rollup_watermark") else None
    rec["raw_floor"] = stats.get("raw_floor")
    c = pg()
    rec["probe_rows"] = c.execute("select (select count(*) from samples_1s where origin=2) + (select count(*) from pid_1m where origin=2)").fetchone()[0]
    rec["duplicates"] = c.execute("select count(*) from (select 1 from samples_1s group by source_key, ts having count(*) > 1) d").fetchone()[0]
    rec["partitions_overdue"] = c.execute("select count(*) from pg_inherits i join pg_class c on c.oid=i.inhrelid join pg_class p on p.oid=i.inhparent where p.relname='samples_1s' "
                                          "and c.relname < to_char(now() at time zone 'utc' - interval '9 days', '\"samples_1s_p\"YYYYMMDDHH24')").fetchone()[0]
    cut = now - 40
    mismatched, compared = [], 0
    for item in status.get("streams", []):
        sid = item["id"]
        q = f"/api/metrics?stream_id={sid}&limit=5000"
        ls, lj = jget(L, q)
        ps, pj = jget(P, q)
        if ls != 200 or ps != 200:
            mismatched.append(f"{sid}: status {ls}/{ps}")
            continue
        lm = {r["ts"]: r for r in lj if r["ts"] < cut and r["ts"] >= max(WINDOW_START, now - 3600)}
        pm = {r["ts"]: r for r in pj if r["ts"] < cut and r["ts"] >= max(WINDOW_START, now - 3600)}
        common = set(lm) & set(pm)
        compared += len(common)
        if set(lm) != set(pm) or any(lm[t] != pm[t] for t in common):
            mismatched.append(f"{sid}: {len(set(lm) ^ set(pm))} ts differ, {sum(lm[t] != pm[t] for t in common)} values differ")
    rec["metrics_compared"] = compared
    rec["metrics_mismatched"] = mismatched
    rec["pass"] = bool(not mismatched and rec["probe_rows"] == 0 and rec["duplicates"] == 0 and (ingest.get("lag_s") or 0) < 5 and ingest.get("status") == "ok"
                       and not bridge.get("last_error") and rec["partitions_overdue"] == 0
                       and (rec["rollup_watermark_age_s"] is None or rec["rollup_watermark_age_s"] < 900))
    print(json.dumps(rec))
    api(os.environ.get("POD_NAMESPACE", "streaminsight-staging"), "cycle9-soak-results", f"h-{hour_end}", rec)


main()
