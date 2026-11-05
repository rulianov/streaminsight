#!/usr/bin/env python3
"""24 h shadow evaluation (design 11.2 SH, R2). Input: ConfigMaps cycle12-shadow-results (hourly records h-<end>) and cycle12-r2-samples (s-<epoch>), as JSON files.
Usage: d_final.py <shadow-cm.json> <r2-cm.json> <window_start_epoch> [--pods pods.json]
Prints a per-criterion verdict; exit 0 when all criteria pass."""
import json
import statistics
import sys
from collections import defaultdict

cm = json.load(open(sys.argv[1]))["data"]
r2cm = json.load(open(sys.argv[2]))["data"]
h0 = float(sys.argv[3])
pods = json.load(open(sys.argv[5]))["items"] if len(sys.argv) > 5 and sys.argv[4] == "--pods" else []
recs = sorted((json.loads(v) for k, v in cm.items() if k.startswith("h-")), key=lambda r: r["end"])
recs = [r for r in recs if r["start"] >= h0 - 1 and r["end"] <= h0 + 86400 + 1]
fails = []


def verdict(name, good, detail=""):
    print(("PASS" if good else "FAIL") + f": {name}" + (f"  [{detail}]" if detail else ""))
    if not good:
        fails.append(name)


n = len(recs)
verdict("24 consecutive hourly records in the window", n == 24 and all(abs(b["start"] - a["end"]) < 2 for a, b in zip(recs, recs[1:])), f"{n} records")
import os
if n != 24 and not os.environ.get("PARTIAL"):
    print("\nstopping: the window is incomplete (set PARTIAL=1 to evaluate what exists, e.g. R2 snapshots)")
    sys.exit(1)
ids = sorted(recs[0]["streams"]) if recs else []
scheme = {i: recs[0]["streams"][i]["scheme"] for i in ids} if recs else {}
print(f"window {h0:.0f}..{h0 + 86400:.0f}, sources {len(ids)}")
# 1 bitrate
print("\n1. Bitrate mean difference over aligned seconds (limit 0.1 %)")
rows1 = []
for i in ids:
    sp = sum(r["streams"][i]["bitrate_sumP"] for r in recs)
    sl = sum(r["streams"][i]["bitrate_sumL"] for r in recs)
    nn = sum(r["streams"][i]["bitrate_n"] for r in recs)
    ex = sum(r["streams"][i]["bitrate_excluded"] for r in recs)
    d = abs(sp - sl) / sl * 100 if sl else float("nan")
    rows1.append((i, nn, ex, sp / nn if nn else 0, sl / nn if nn else 0, d))
    print(f"  {i:28} n={nn:6} excluded={ex:5} meanP={sp / max(nn, 1):14.0f} meanL={sl / max(nn, 1):14.0f} diff={d:.4f}%")
verdict("bitrate mean difference < 0.1 % on every source", all(r[5] < 0.1 for r in rows1 if r[1] > 0) and all(r[1] > 80000 for r in rows1), "n >= 80000 aligned seconds required")
# 2 counters
print("\n2. CC / TEI / sync error increments per hour (multicast exact; SRT/RIST outside transport windows)")
bad2 = []
for i in ids:
    for r in recs:
        s = r["streams"][i]
        for c in ("cc_errors", "tei_errors", "sync_errors"):
            if s[c]["P"] != s[c]["L"]:
                bad2.append((i, int(r["end"]), c, s[c]["P"], s[c]["L"], s[c]["P_all"], s[c]["L_all"], scheme[i]))
for b in bad2[:40]:
    print(f"  DIFF {b[0]} hour_end={b[1]} {b[2]} P={b[3]} L={b[4]} (unexcluded P={b[5]} L={b[6]}) {b[7]}")
verdict("error counters equal in every hour on every source", not bad2, f"{len(bad2)} differing (source, hour, counter) cells")
mc = [b for b in bad2 if b[7] == "udp"]
verdict("multicast sources: exactly equal", not mc, f"{len(mc)} differing cells")
excl = defaultdict(int)
for r in recs:
    for i in ids:
        for w in r["streams"][i].get("excluded_windows", []):
            excl[i] += 1
print("  excluded SRT/RIST windows (count of listed windows per source):", dict(excl))
# 3 alarms
print("\n3. Alarm code multisets per (source, hour); RECEIVER_RESTART must be 0 on both sides")
bad3 = [(i, int(r["end"]), r["streams"][i]["alarm_codes_P"], r["streams"][i]["alarm_codes_L"]) for r in recs for i in ids if not r["streams"][i]["alarm_codes_equal"]]
for b in bad3[:30]:
    print(f"  DIFF {b[0]} hour_end={b[1]} P={b[2]} L={b[3]}")
verdict("alarm code multisets equal in every (source, hour)", not bad3, f"{len(bad3)} differing cells")
tol3 = []
for r in recs:
    for i in ids:
        a, b = r["streams"][i]["alarm_codes_P"], r["streams"][i]["alarm_codes_L"]
        for c in set(a) | set(b):
            if abs(a.get(c, 0) - b.get(c, 0)) > max(2, 0.05 * max(a.get(c, 0), b.get(c, 0))):
                tol3.append((i, int(r["end"]), c, a.get(c, 0), b.get(c, 0)))
print(f"  INFO (not a gate): cells whose code counts differ by more than max(2, 5 %): {len(tol3)}" + ("; " + ", ".join(f"{t[0]}/{t[2]} P={t[3]} L={t[4]}" for t in tol3[:8]) if tol3 else "")
      + "  [alarms are rate limited to one per 10 s per (code, pid), so a persistent condition can differ by the limiter phase]")
rr = sum(r["streams"][i]["restart_alarms"]["P"] + r["streams"][i]["restart_alarms"]["L"] for r in recs for i in ids)
verdict("RECEIVER_RESTART count 0 on both sides", rr == 0, f"{rr}")
# 4 drops
sd = max((r["streams"][i]["socket_drops_total_max_P"] for r in recs for i in ids), default=0)
rd = sum(r["streams"][i]["receiver_drops_alarms_P"] for r in recs for i in ids)
verdict("0 socket drops on every probe and no RECEIVER_DROPS", sd == 0 and rd == 0, f"socket_drops_total max {sd}, RECEIVER_DROPS {rd}")
# 5 SRT stats
print("\n5. SRT stats per minute / hour (RTT 5 % or 0.2 ms, counters 5 % or 2 packets per hour)")
bad5, rttbad, rttcmp, worst = [], 0, 0, 0.0
for r in recs:
    for i in ids:
        s = r["streams"][i].get("srt")
        if not s:
            continue
        rttbad += s["rtt_minutes_outside_tol"]
        rttcmp += s["rtt_minutes_compared"]
        worst = max(worst, s["rtt_worst_abs_diff_ms"])
        for k in ("lost", "dropped", "retrans", "belated"):
            p, l = s["totals_P"][k], s["totals_L"][k]
            if abs(p - l) > max(0.05 * max(p, l), 2):
                bad5.append((i, int(r["end"]), k, p, l))
for b in bad5[:30]:
    print(f"  DIFF {b[0]} hour_end={b[1]} {b[2]} P={b[3]} L={b[4]}")
print(f"  RTT minutes compared {rttcmp}, outside tolerance {rttbad}, worst absolute difference {worst} ms")
verdict("SRT/RIST counters within tolerance in every hour", not bad5, f"{len(bad5)} cells")
verdict("SRT/RIST RTT within tolerance in every compared minute", rttbad == 0, f"{rttbad} of {rttcmp} minutes")
# telemetry health
print("\nTelemetry health")
dr = max((r["streams"][i]["publisher_drops_max"] for r in recs for i in ids), default=0)
verdict("publisher_drops == 0", dr == 0, f"max {dr}")
tb = max(r["telemetry_bytes"] for r in recs) if recs else 0
verdict("TELEMETRY stream below 300 MB", tb < 300_000_000, f"max {tb / 1e6:.0f} MB")
ka = max((r["kv_age_max_s"] or 0) for r in recs) if recs else 0
verdict("KV entries never older than 6 s at collection", ka <= 6, f"max {ka}")
gaps = sum(r["streams"][i]["gaps_gt_3s_P"] for r in recs for i in ids)
verdict("no probe telemetry gap longer than 3 s", gaps == 0, f"{gaps} gaps; max gap {max([(r['streams'][i]['max_gap_s_P'] or 0) for r in recs for i in ids] or [0])} s")
trunc = [r["end"] for r in recs if r["list_truncated"] or any(r["streams"][i]["L_truncated"] for i in ids)]
verdict("legacy listings were not truncated", not trunc, f"{len(trunc)} hours")
cov = min((r["streams"][i]["rows_P"] / 3600 for r in recs for i in ids), default=0)
print(f"  minimum hourly probe row coverage {cov * 100:.1f} %")
verdict("every hour has >= 99 % of the probe's 1 Hz rows", cov >= 0.99)
# R2
print("\nR2 resources (10-minute cgroup samples)")
smp = sorted((json.loads(v) for k, v in r2cm.items() if k.startswith("s-")), key=lambda s: s["t"])
smp = [s for s in smp if h0 <= s["t"] <= h0 + 86400 + 600]
print(f"  samples in the window: {len(smp)}")
req = {p["metadata"]["name"]: p["spec"]["containers"][0]["resources"]["requests"] for p in pods}


def mi(x):
    return float(x[:-2]) if x.endswith("Mi") else float(x[:-1])


tab = []
for name in sorted({n for s in smp for n in s["pods"] if n.startswith("probe-ls-") and "c12-synth" not in n}):
    ser = [(s["t"], s["pods"][name]) for s in smp if name in s["pods"]]
    if len(ser) < 3:
        continue
    cpu = [(b[1]["usage_usec"] - a[1]["usage_usec"]) / 1e6 / (b[0] - a[0]) * 1000 for a, b in zip(ser, ser[1:]) if b[1]["usage_usec"] >= a[1]["usage_usec"]]
    anon = [x[1]["anon"] / 1048576 for x in ser]
    cur = [x[1]["mem_current"] / 1048576 for x in ser]
    sup = [x[1]["procs"].get("supervisor", {}).get("rss_kb", 0) / 1024 for x in ser]
    trk = [x[1]["procs"].get("tracker", {}).get("rss_kb", 0) / 1024 for x in ser]
    rq = req.get(name, {})
    rc, rm = (float(rq["cpu"][:-1]) if rq.get("cpu") else None), (mi(rq["memory"]) if rq.get("memory") else None)
    tab.append((name, statistics.mean(cpu), max(cpu), rc, statistics.mean(anon), max(cur), rm, statistics.mean(sup), statistics.mean(trk)))
    print(f"  {name[9:]:36} cpu mean {statistics.mean(cpu):6.0f}m max {max(cpu):6.0f}m req {rc}m | anon mean {statistics.mean(anon):6.0f} Mi, current max {max(cur):6.0f} Mi, req {rm} Mi | supervisor {statistics.mean(sup):4.1f} Mi, tracker {statistics.mean(trk):4.1f} Mi")
if tab:
    off_c = [t for t in tab if t[3] and abs(t[1] - t[3]) / t[3] > 0.2]
    off_m = [t for t in tab if t[6] and abs(t[4] - t[6]) / t[6] > 0.2]
    verdict("pod CPU within 20 % of the section 9.3 request on every probe (else corrected coefficients are reported)", not off_c, f"{len(off_c)} of {len(tab)} outside")
    verdict("pod memory (anon mean) within 20 % of the request on every probe (else corrected coefficients are reported)", not off_m, f"{len(off_m)} of {len(tab)} outside")
    # corrected coefficients (plan 5.4): least squares on the measured means
    import itertools
    spec_of = {p["metadata"]["name"]: json.loads(p["metadata"]["annotations"]["streaminsight.io/spec"]) for p in pods}
    mbps_of = {}
    for i in ids:
        sp = sum(r["streams"][i]["bitrate_sumP"] for r in recs)
        nn = sum(r["streams"][i]["bitrate_n"] for r in recs)
        mbps_of[i] = sp / nn / 1e6 if nn else None
    def solve(rows, ys):
        k = len(rows[0])
        A = [[sum(r[a] * r[b] for r in rows) for b in range(k)] + [sum(r[a] * y for r, y in zip(rows, ys))] for a in range(k)]
        for c in range(k):
            p = max(range(c, k), key=lambda r: abs(A[r][c]))
            A[c], A[p] = A[p], A[c]
            for r in range(k):
                if r != c and A[c][c]:
                    f = A[r][c] / A[c][c]
                    A[r] = [x - f * y for x, y in zip(A[r], A[c])]
        return [A[i][k] / A[i][i] for i in range(k)]
    pts = []
    for t in tab:
        sp = spec_of.get(t[0])
        if not sp or not mbps_of.get(sp["sourceId"]):
            continue
        mb = mbps_of[sp["sourceId"]]
        tool = 1.0 if sp["url"].split(":", 1)[0] in ("srt", "rist") else 0.0
        pts.append((mb, sp.get("captureSeconds", 60) * mb / 8, tool, t[1], t[4]))
    if len(pts) >= 5:
        cpu_fit = solve([[1.0, p[0]] for p in pts], [p[3] for p in pts])
        mem_fit = solve([[1.0, p[1], p[2]] for p in pts], [p[4] for p in pts])
        print(f"  corrected CPU model (least squares over {len(pts)} probes): {cpu_fit[0]:.0f}m + {cpu_fit[1]:.1f}m x Mb/s   (plan 5.4: 30m + 7m x Mb/s)")
        print(f"  corrected memory model (anon mean): {mem_fit[0]:.0f} Mi + {mem_fit[1]:.2f} x (captureSeconds x Mb/s / 8) + {mem_fit[2]:.0f} Mi for an SRT/RIST tool   (design 9.3: 100 + 1.0 x ring + 15 tool + 40 supervisor)")
    sup = statistics.mean(t[7] for t in tab)
    print(f"  supervisor RSS mean {sup:.1f} MiB (+ multiprocessing resource tracker {statistics.mean(t[8] for t in tab):.1f} MiB); design estimate 40 MiB, inline fallback if > 30 MiB")
# receiver CPU vs legacy
print("\n  receiver CPU/RSS, probe vs legacy (same definition, hourly means from the shadow records)")
badc = []
for i in ids:
    cp = [r["streams"][i]["cpu_mean_P"] for r in recs if r["streams"][i].get("cpu_mean_P") is not None]
    cl = [r["streams"][i]["cpu_mean_L"] for r in recs if r["streams"][i].get("cpu_mean_L") is not None]
    rp = [r["streams"][i]["rss_mean_P"] for r in recs if r["streams"][i].get("rss_mean_P") is not None]
    rl = [r["streams"][i]["rss_mean_L"] for r in recs if r["streams"][i].get("rss_mean_L") is not None]
    if cp and cl:
        mp, ml = statistics.mean(cp), statistics.mean(cl)
        print(f"  {i:28} cpu% P={mp:6.2f} L={ml:6.2f} ({(mp - ml) / ml * 100:+5.1f} %)  rss P={statistics.mean(rp) / 1048576:6.0f} MiB L={statistics.mean(rl) / 1048576:6.0f} MiB")
        if abs(mp - ml) / ml > 0.2:
            badc.append(i)
verdict("probe receiver CPU within 20 % of legacy's on every input", not badc, ", ".join(badc))
print("\n" + ("ALL CRITERIA PASSED" if not fails else f"{len(fails)} CRITERIA FAILED: " + "; ".join(fails)))
sys.exit(1 if fails else 0)
