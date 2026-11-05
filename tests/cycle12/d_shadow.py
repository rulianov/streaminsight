"""Hourly shadow record (design 11.2 SH). Runs in the CronJob `cycle12-shadow` (probe-worker image, namespace streaminsight-ingest) and ad hoc.
Compares, for [start, end) (default: the previous closed hour), the probe telemetry on NATS (TELEMETRY si.v1.telemetry.sample.>, EVENTS si.v1.alarm.raised with
data.origin == probe) with legacy-core (read-only GET /api/metrics, /api/alarms/list, /api/streams/<id>/srt). Per source it records the SUMS needed to evaluate the 24 h
criteria afterwards (bitrate sums over aligned 1 s pairs, counter increments, alarm code multisets, SRT minute aggregates), plus telemetry health.
The record goes to ConfigMap cycle12-shadow-results under key h-<end epoch> through the Kubernetes API (ServiceAccount si12-shadow, Role: get/patch that one ConfigMap)."""
import argparse
import asyncio
import bisect
import datetime
import json
import os
import ssl
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

sys.path.insert(0, "/work")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib12 import L, NATS, jget  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--start", type=float, default=0)
ap.add_argument("--end", type=float, default=0)
ap.add_argument("--no-store", action="store_true")
ap.add_argument("--key", default="")
args = ap.parse_args()
now = time.time()
end = args.end or int(now // 3600) * 3600
start = args.start or end - 3600
PAD = 6.0                                        # rows around the window, so counter increments at the edges and nearest-neighbour pairs exist
TRANSPORT = {"SRT_DROPPED", "RIST_LOST", "INPUT_RECONNECT", "NO_SIGNAL"}
EXCL_PAD = 5.0
COUNTERS = ("cc_errors", "tei_errors", "sync_errors")


def pairs_align(pr, lr):
    """nearest L row within 0.5 s for each P row, each L row used once. pr, lr: lists sorted by ts (first element)."""
    lts = [r[0] for r in lr]
    used, out = set(), []
    for i, p in enumerate(pr):
        j = bisect.bisect_left(lts, p[0])
        best = None
        for k in (j - 1, j):
            if 0 <= k < len(lr) and k not in used and abs(lr[k][0] - p[0]) <= 0.5 and (best is None or abs(lr[k][0] - p[0]) < abs(lr[best][0] - p[0])):
                best = k
        if best is not None:
            used.add(best)
            out.append((i, best))
    return out


def increments(rows, idx):
    """[(ts, increment)] of a cumulative counter, reset aware (a decrease means a restart: the new value is the increment)."""
    out, prev = [], None
    for r in rows:
        v = r[idx]
        if v is None:
            continue
        if prev is not None:
            out.append((r[0], v - prev if v >= prev else v))
        prev = v
    return out


def in_windows(t, wins):
    return any(a <= t <= b for a, b in wins)


async def read_nats():
    import nats
    from nats.js.api import ConsumerConfig, DeliverPolicy
    nc = await nats.connect(NATS, connect_timeout=5)
    js = nc.jetstream()
    st = datetime.datetime.fromtimestamp(start - PAD - 2, datetime.timezone.utc)
    samples = defaultdict(list)          # id -> [(ts, bitrate, cc, tei, sync, socket_drops_total, publisher_drops, status, boot)]
    srt_pts = defaultdict(list)
    seqs = defaultdict(list)
    sub = await js.subscribe("si.v1.telemetry.sample.>", stream="TELEMETRY", ordered_consumer=True,
                             config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME, opt_start_time=st.isoformat().replace("+00:00", "Z")))
    n = 0
    t_stop = time.time() + 400
    while time.time() < t_stop:
        try:
            m = await sub.next_msg(timeout=4)
        except Exception:  # noqa: BLE001
            break
        d = json.loads(m.data)
        data, row = d.get("data", {}), d.get("data", {}).get("row", {})
        if data.get("origin") != "probe":
            continue
        ts = row.get("ts") or d.get("ts")
        n += 1
        if ts > end + PAD:
            break
        sid = d["source_id"]
        samples[sid].append((ts, row.get("bitrate_bps"), row.get("cc_errors"), row.get("tei_errors"), row.get("sync_errors"), row.get("socket_drops_total"),
                             data.get("publisher_drops"), data.get("status"), data.get("boot"), row.get("receiver_cpu_percent"), row.get("receiver_rss_bytes")))
        if data.get("srt"):
            srt_pts[sid].append(data["srt"])
    await sub.unsubscribe()
    alarms = defaultdict(list)
    sub = await js.subscribe("si.v1.alarm.raised", stream="EVENTS", ordered_consumer=True,
                             config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME, opt_start_time=st.isoformat().replace("+00:00", "Z")))
    while True:
        try:
            m = await sub.next_msg(timeout=3)
        except Exception:  # noqa: BLE001
            break
        d = json.loads(m.data)
        data = d.get("data", {})
        if data.get("origin") != "probe":
            continue
        alarms[d["source_id"]].append((d["ts"], data["code"], data.get("pid"), data.get("shadow")))
    await sub.unsubscribe()
    info = {}
    for s in ("TELEMETRY", "EVENTS"):
        si = await js.stream_info(s)
        info[s] = {"bytes": si.state.bytes, "msgs": si.state.messages}
    kv = await js.key_value("SOURCE_STATE_SHADOW")
    ages = {}
    for key in await kv.keys():
        e = await kv.get(key)
        ages[key] = round(time.time() - json.loads(e.value).get("published_at", 0), 1)
    await nc.close()
    return samples, srt_pts, alarms, info, ages, n


def legacy_rows(sid):
    q = urllib.parse.quote(sid, safe="")
    s, rows, _ = jget(L, f"/api/metrics?stream_id={q}&since={start - PAD}&limit=5000", timeout=60)
    out = []
    for r in rows or []:
        if start - PAD <= r["ts"] < end + PAD:
            out.append((r["ts"], r["bitrate_bps"], r["cc_errors"], r["tei_errors"], r["sync_errors"], r.get("socket_drops_total"), r.get("receiver_cpu_percent"), r.get("receiver_rss_bytes")))
    out.sort()
    return out, (len(rows or []) >= 5000)


def main():
    s, st, _ = jget(L, "/api/status", timeout=30)
    streams = st["streams"] if isinstance(st, dict) else st
    ids = [(x["id"], x["url"].split(":", 1)[0]) for x in streams]
    samples, srt_pts, p_alarms, info, ages, nmsg = asyncio.run(read_nats())
    s, la, _ = jget(L, f"/api/alarms/list?since={start - PAD}&until={end + PAD}&limit=10000", timeout=60)
    la = la or []
    l_alarms = defaultdict(list)
    for a in la:
        l_alarms[a["stream_id"]].append((a["ts"], a["code"], a.get("pid"), a.get("priority")))
    rec = {"start": start, "end": end, "recorded_at": time.time(), "nats_msgs": nmsg, "streams": {}, "list_truncated": len(la) >= 10000,
           "telemetry_bytes": info["TELEMETRY"]["bytes"], "events_bytes": info["EVENTS"]["bytes"], "kv_age_max_s": max(ages.values()) if ages else None, "kv_keys": len(ages)}
    for sid, scheme in ids:
        P = sorted(r for r in samples.get(sid, []) if start - PAD <= r[0] < end + PAD)
        Lr, trunc = legacy_rows(sid)
        transport = scheme in ("srt", "rist")
        al = [a for a in l_alarms.get(sid, []) if start <= a[0] < end]
        ap_ = [a for a in p_alarms.get(sid, []) if start <= a[0] < end]
        wins = []
        if transport:
            for a in (l_alarms.get(sid, []) + p_alarms.get(sid, [])):
                if a[1] in TRANSPORT:
                    wins.append((a[0] - EXCL_PAD, a[0] + EXCL_PAD))
        # bitrate over aligned pairs
        al_pairs = pairs_align(P, Lr)
        sumP = sumL = 0.0
        n = nexcl = 0
        for i, j in al_pairs:
            p, l = P[i], Lr[j]
            if not (start <= p[0] < end):
                continue
            if (p[1] or 0) <= 0 or (l[1] or 0) <= 0 or in_windows(p[0], wins):
                nexcl += 1
                continue
            sumP += p[1]
            sumL += l[1]
            n += 1
        r = {"scheme": scheme, "rows_P": sum(1 for x in P if start <= x[0] < end), "rows_L": sum(1 for x in Lr if start <= x[0] < end), "aligned": len(al_pairs), "bitrate_n": n,
             "bitrate_excluded": nexcl, "bitrate_sumP": sumP, "bitrate_sumL": sumL, "L_truncated": trunc}
        # counters
        for k, c in enumerate(COUNTERS):
            ip = [x for x in increments(P, 2 + k) if start <= x[0] < end]
            il = [x for x in increments(Lr, 2 + k) if start <= x[0] < end]
            r[c] = {"P": sum(v for t, v in ip if not in_windows(t, wins)), "L": sum(v for t, v in il if not in_windows(t, wins)),
                    "P_all": sum(v for t, v in ip), "L_all": sum(v for t, v in il)}
        # sockets, publisher
        r["socket_drops_total_max_P"] = max([x[5] or 0 for x in P] or [0])
        r["publisher_drops_max"] = max([x[6] or 0 for x in P] or [0])
        r["status_not_running_P"] = sum(1 for x in P if start <= x[0] < end and x[7] != "running")
        ts_in = [x[0] for x in P if start <= x[0] < end]
        gaps = [b - a for a, b in zip(ts_in, ts_in[1:])]
        r["max_gap_s_P"] = round(max(gaps), 2) if gaps else None
        r["gaps_gt_3s_P"] = sum(1 for g in gaps if g > 3)
        tl = [x[0] for x in Lr if start <= x[0] < end]
        gl = [b - a for a, b in zip(tl, tl[1:])]
        r["max_gap_s_L"] = round(max(gl), 2) if gl else None
        r["boots_P"] = len({x[8] for x in P if start <= x[0] < end})
        # receiver CPU / RSS (same definition on both sides: the receiver child, psutil), hourly means
        for nm, rows, ci in (("P", [x for x in P if start <= x[0] < end], 9), ("L", [x for x in Lr if start <= x[0] < end], 6)):
            cpu = [x[ci] for x in rows if x[ci] is not None]
            rss = [x[ci + 1] for x in rows if x[ci + 1] is not None]
            r["cpu_mean_" + nm] = round(sum(cpu) / len(cpu), 2) if cpu else None
            r["rss_mean_" + nm] = round(sum(rss) / len(rss)) if rss else None
            r["rss_max_" + nm] = max(rss) if rss else None
        # alarms
        def codes(lst):
            return Counter(a[1] for a in lst if not (transport and (a[1] in TRANSPORT or in_windows(a[0], wins))))
        cP, cL = codes(ap_), codes(al)
        r["alarm_codes_P"], r["alarm_codes_L"] = dict(cP), dict(cL)
        r["alarm_codes_equal"] = cP == cL
        r["transport_alarms"] = {"P": dict(Counter(a[1] for a in ap_ if a[1] in TRANSPORT)), "L": dict(Counter(a[1] for a in al if a[1] in TRANSPORT))}
        r["restart_alarms"] = {"P": sum(1 for a in ap_ if a[1] == "RECEIVER_RESTART"), "L": sum(1 for a in al if a[1] == "RECEIVER_RESTART")}
        r["receiver_drops_alarms_P"] = sum(1 for a in ap_ if a[1] == "RECEIVER_DROPS")
        r["excluded_windows"] = [[round(a, 1), round(b, 1)] for a, b in sorted(set(wins)) if end >= a and start <= b][:12] if transport else []
        # SRT minute aggregates (P: replicate Store.srt_metric; L: /api/streams/<id>/srt history rows, 60 s buckets)
        if transport:
            minute = {}
            for pt in srt_pts.get(sid, []):
                if not pt.get("connected") or pt.get("stale"):
                    continue
                m0 = int(pt["t"] // 60) * 60
                if not (start <= m0 < end):
                    continue
                e = minute.setdefault(m0, [0, 0.0, 0, 0, 0, 0, 0, 0])
                e[0] += 1
                if pt.get("rtt_ms") is not None:
                    e[1] += pt["rtt_ms"]
                    e[2] += 1
                for q, key in enumerate(("packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated")):
                    e[3 + q] += pt.get(key, 0) or 0
            q = urllib.parse.quote(sid, safe="")
            sc, rep, _ = jget(L, f"/api/streams/{q}/srt?since={start}&until={end - 0.001}", timeout=60)
            hist = {int(h["t"]): h for h in (rep or {}).get("history", [])} if sc == 200 and rep else {}
            tot = {"P": {k: 0 for k in ("lost", "dropped", "retrans", "belated", "unique")}, "L": {k: 0 for k in ("lost", "dropped", "retrans", "belated", "unique")}}
            rtt_bad = rtt_cmp = 0
            worst = 0.0
            for m0 in sorted(set(minute) | set(hist)):
                e, h = minute.get(m0), hist.get(m0)
                if e:
                    for k, v in zip(("unique", "lost", "dropped", "retrans", "belated"), e[3:]):
                        tot["P"][k] += v
                if h:
                    for k, key in zip(("unique", "lost", "dropped", "retrans", "belated"), ("packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated")):
                        tot["L"][k] += h.get(key) or 0
                if e and h and e[2] and h.get("rtt_ms") is not None:
                    rp, rl = e[1] / e[2], h["rtt_ms"]
                    rtt_cmp += 1
                    worst = max(worst, abs(rp - rl))
                    if abs(rp - rl) > max(0.05 * rl, 0.2):
                        rtt_bad += 1
            r["srt"] = {"minutes_P": len(minute), "minutes_L": len(hist), "rtt_minutes_compared": rtt_cmp, "rtt_minutes_outside_tol": rtt_bad, "rtt_worst_abs_diff_ms": round(worst, 3),
                        "totals_P": tot["P"], "totals_L": tot["L"], "L_status": sc}
        rec["streams"][sid] = r
    rec["telemetry_ok"] = rec["telemetry_bytes"] < 300_000_000 and all(v["publisher_drops_max"] == 0 for v in rec["streams"].values())
    key = args.key or f"h-{int(end)}"
    text = json.dumps(rec, separators=(",", ":"))
    print(key, len(text), "bytes", {k: (v["rows_P"], v["rows_L"], v["bitrate_n"]) for k, v in rec["streams"].items()})
    if not args.no_store and os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token"):
        tok = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read()
        ns = open("/var/run/secrets/kubernetes.io/serviceaccount/namespace").read()
        body = json.dumps({"data": {key: text}}).encode()
        rq = urllib.request.Request(f"https://kubernetes.default.svc/api/v1/namespaces/{ns}/configmaps/cycle12-shadow-results", data=body, method="PATCH",
                                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/merge-patch+json"})
        ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
        print("stored", urllib.request.urlopen(rq, context=ctx, timeout=20).status)
    else:
        print("REC " + text)


main()
