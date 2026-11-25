#!/usr/bin/env python3
"""Cycle 16 G4 parity comparison of production ("prod") and the cluster ("new") from the collector output (collect.py).

usage: compare.py <dir with status-YYYYmmddHH.jsonl and alarms-<epoch>-<side>.json> [--json out.json] [--exclude <hour epoch>[,..]]
(--exclude drops hours disturbed on purpose, for example by a deployment that restarted the probes; they are listed in the report)

Per source and clock hour (UTC), only hours in which both sides have samples:
  * mean bitrate within 0.5 %
  * cc/tei/sync error increments equal for multicast (udp://, rtp://) sources (counter resets are tolerated: only positive steps are summed)
  * SRT/RIST: srt.dropped_60s 0 on both sides in the hour; unique packet rate (TS packets per second between snapshots) within 0.01 % pooled over the window (per hour: information)
  * alarm code sets equal per (source, hour); counts within max(3, 2 %) per hour and max(3, 1 %) over all hours
  * probe restarts of the new side (receiver_restarts increments) are reported
Exit status 0 when every check passes, 1 otherwise. Read-only; stdlib only.
"""
import glob
import json
import os
import sys
from collections import defaultdict

HOUR = 3600


def load_status(d):
    rows = defaultdict(list)  # (side, id) -> [(t, url, metrics)]
    for path in sorted(glob.glob(os.path.join(d, "status-*.jsonl"))):
        for line in open(path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            for s in (r.get("d") or {}).get("streams") or []:
                m = s.get("metrics") or {}
                if s.get("status") != "running" or "bitrate_bps" not in m:
                    continue
                rows[(r["side"], s["id"])].append((r["t"], s.get("url", ""), m, s))
    return rows


def increments(samples, key):
    """Sum of positive steps of a cumulative counter (a reset after a restart adds the new value)."""
    total, prev = 0, None
    for v in samples:
        v = v or 0
        if prev is not None:
            total += v - prev if v >= prev else v
        prev = v
    return total


def hourly(rows):
    out = defaultdict(lambda: defaultdict(list))  # (side, id) -> hour -> [(t, url, m, s)]
    for k, lst in rows.items():
        for rec in lst:
            out[k][int(rec[0] // HOUR) * HOUR].append(rec)
    return out


def snap(rec):
    """Time of the counter snapshot (the probe's own clock) when present, else the collector's poll time."""
    return rec[3].get("snapshot_at") or rec[2].get("sampled_at") or rec[0]


def rel(a, b):
    return abs(a - b) / max(abs(a), abs(b), 1e-9)


def srt_of(s):
    return s.get("srt") or {}


def compare_status(rows):
    res, hours = [], hourly(rows)
    ids = sorted({k[1] for k in rows if ("prod", k[1]) in rows and ("new", k[1]) in rows})
    for sid in ids:
        for h in sorted(set(hours[("prod", sid)]) & set(hours[("new", sid)])):
            p, n = hours[("prod", sid)][h], hours[("new", sid)][h]
            if len(p) < 30 or len(n) < 30:
                continue  # partial hour (start or end of the window)
            url = p[0][1]
            mc = url.split(":")[0] in ("udp", "rtp")
            bp = sum(r[2]["bitrate_bps"] for r in p) / len(p)
            bn = sum(r[2]["bitrate_bps"] for r in n) / len(n)
            row = {"id": sid, "hour": h, "kind": "multicast" if mc else url.split(":")[0], "bitrate_prod": bp, "bitrate_new": bn,
                   "bitrate_diff_pct": 100 * rel(bp, bn)}
            row["bitrate_ok"] = row["bitrate_diff_pct"] <= 0.5 or bp == bn == 0
            if mc:
                for key in ("cc_errors", "tei_errors", "sync_errors"):
                    a, b = (increments([r[2].get(key) for r in x], key) for x in (p, n))
                    row[key] = (a, b)
                row["errors_ok"] = all(a == b for a, b in (row[k] for k in ("cc_errors", "tei_errors", "sync_errors")))
            else:
                # the status API exposes `srt.dropped_60s` (a 60 s window) and the TS packet counter; `unique` is judged pooled over the window
                dp, dn = (max([(r[3].get("srt") or {}).get("dropped_60s") or 0 for r in x]) for x in (p, n))
                pk = [increments([r[2].get("packets") for r in x], "p") / max(snap(x[-1]) - snap(x[0]), 1) for x in (p, n)]
                row["drops"] = (dp, dn)
                row["packets_per_s"] = tuple(pk)
                row["unique_diff_pct"] = 100 * rel(*pk)  # per hour: information only (VBR phase and snapshot timing, about 0.02 %)
                row["errors_ok"] = dp == 0 and dn == 0
            res.append(row)
    return res


def load_alarms(d):
    out = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))  # side -> (sid, hour) -> code -> count
    for path in glob.glob(os.path.join(d, "alarms-*-*.json")):
        side = path.rsplit("-", 1)[1].split(".")[0]
        try:
            data = json.load(open(path))["d"]
        except (ValueError, KeyError):
            continue
        if not isinstance(data, list):
            continue
        for a in data:
            hour = int(a["ts"] // HOUR) * HOUR
            out[side][(a.get("stream_id") or "", hour)][a["code"]] += 1
    return out


def compare_alarms(alarms, covered_hours, ids):
    res, total_p, total_n = [], 0, 0
    keys = {k for s in alarms.values() for k in s if k[1] in covered_hours and (k[0] in ids or not k[0])}
    for key in sorted(keys):
        p, n = alarms["prod"].get(key, {}), alarms["new"].get(key, {})
        cp, cn = sum(p.values()), sum(n.values())
        total_p += cp
        total_n += cn
        tol = max(3, 0.02 * max(cp, cn))
        res.append({"id": key[0], "hour": key[1], "codes_prod": sorted(p), "codes_new": sorted(n), "count": (cp, cn),
                    "codes_ok": set(p) == set(n), "count_ok": abs(cp - cn) <= tol})
    total_ok = abs(total_p - total_n) <= max(3, 0.01 * max(total_p, total_n))
    return res, (total_p, total_n, total_ok)


def main(argv):
    d = argv[1]
    rows = load_status(d)
    excl = set()
    if "--exclude" in argv:
        excl = {int(x) for x in argv[argv.index("--exclude") + 1].split(",") if x}
    st = [r for r in compare_status(rows) if r["hour"] not in excl]
    hours = {r["hour"] for r in st}
    ids = {r["id"] for r in st}
    al, tot = compare_alarms(load_alarms(d), hours - excl, ids)
    if excl:
        print("excluded hours (UTC epoch):", sorted(excl))
    restarts = {}
    for (side, sid), lst in rows.items():
        if side == "new":
            restarts[sid] = increments([r[3].get("receiver_restarts") for r in lst], "r")
    pooled = {}
    for sid in sorted(ids):
        rs = [r for r in st if r["id"] == sid and "packets_per_s" in r]
        if rs:
            pp = sum(r["packets_per_s"][0] for r in rs) / len(rs)
            pn = sum(r["packets_per_s"][1] for r in rs) / len(rs)
            pooled[sid] = 100 * rel(pp, pn)
    pooled_bad = {k: v for k, v in pooled.items() if v > 0.01}
    bad = [r for r in st if not (r["bitrate_ok"] and r["errors_ok"])]
    abad = [r for r in al if not (r["codes_ok"] and r["count_ok"])]
    print(f"compared {len(st)} source-hours ({len(ids)} sources, {len(hours)} hours); bitrate/error failures: {len(bad)}")
    for r in bad[:40]:
        print("  FAIL", r["id"], r["hour"], r["kind"], "bitrate diff %.3f%%" % r["bitrate_diff_pct"],
              {k: r[k] for k in ("cc_errors", "tei_errors", "sync_errors", "drops", "unique_diff_pct") if k in r})
    print(f"alarm (source,hour) groups: {len(al)}; failures: {len(abad)}; 24 h totals prod={tot[0]} new={tot[1]} ok={tot[2]}")
    for r in abad[:40]:
        print("  FAIL", r)
    print("SRT/RIST pooled unique packet rate difference % (limit 0.01):", {k: round(v, 4) for k, v in pooled.items()})
    print("new-side probe restarts:", {k: v for k, v in restarts.items() if v} or "none")
    ok = not bad and not abad and tot[2] and not pooled_bad and not any(restarts.values())
    if "--json" in argv:
        json.dump({"status": st, "alarms": al, "totals": tot, "restarts": restarts, "ok": ok}, open(argv[argv.index("--json") + 1], "w"), indent=1)
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
