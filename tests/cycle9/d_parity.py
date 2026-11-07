"""Endpoint parity (gates G4, G5, G6, G17), run in si9-drv. P = metrics-service-api, L = legacy-core, R = the reference pod (baseline code, scratch pipeline).
    d_parity.py real  --ref L [--windows 15m,1h,6h,24h] [--random N] [--streams a,b] [--seed S]     P against L (closed windows inside the bridge window)
    d_parity.py scratch --ref <host:port> --p <host:port> ...                                          scratch service against the stand-in (same data by construction)
Closed windows end at least 20 s ago and lie inside the window (window_start_ts from /v1/metrics/stats); body bytes, status and Content-Type must be identical.
Live windows (/bitrates 5 min and 30 min ending now): equal resolution_s, names and other_pids, equal sample t sets except the newest 2 s, equal values for common samples.
/srt: only streams L lists with an SRT/RIST protocol; /api/metrics: 20 queries (G17)."""
import argparse
import json
import random
import time

from lib9 import L, P, check, finish, http_req, jget, target

WIN = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "6h": 6 * 3600, "24h": 86400}


def get(tgt, path):
    s, h, b, t = http_req(tgt, path)
    return s, h.get("content-type", ""), b


def compare(ref, p, path, bad_list):
    a, b = get(ref, path), get(p, path)
    if a != b:
        bad_list.append(f"{path}: ref {a[0]} {len(a[2])} B, P {b[0]} {len(b[2])} B")
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["real", "scratch"])
    ap.add_argument("--ref", default="L")
    ap.add_argument("--p", default=None)
    ap.add_argument("--windows", default="15m,1h,6h,24h")
    ap.add_argument("--random", type=int, default=20)
    ap.add_argument("--streams", default="")
    ap.add_argument("--seed", type=int, default=9)
    a = ap.parse_args()
    ref = L if a.ref == "L" else target(a.ref)
    p = target(a.p) if a.p else P
    rng = random.Random(a.seed)
    stats = jget(p, "/v1/metrics/stats")[1] or {}
    ws = stats.get("window_start") or {}
    window_start = max(ws.values()) if isinstance(ws, dict) and ws else (ws or 0)
    status = jget(ref, "/api/status")[1]
    streams = [s for s in (a.streams.split(",") if a.streams else [x["id"] for x in (status or {}).get("streams", [])]) if s]
    srt = [x["id"] for x in (status or {}).get("streams", []) if str(x.get("protocol", "")).lower() in ("srt", "rist") or x.get("type") in ("srt", "rist")]
    now = time.time() - 20
    bad = []
    n = 0
    for sid in streams:
        for name in a.windows.split(","):
            span = WIN[name]
            offsets = [90.0] + [90.0 + rng.uniform(0, max(0.0, (now - window_start) - span - 90.0)) for _ in range(a.random)]   # >= 90 s back: a window ending inside the open minute is not closed (/srt, /series differ by the racing newest row)
            for off in offsets:
                until = now - off
                since = until - span
                if since < window_start:
                    continue
                q = f"since={since!r}&until={until!r}"
                for path in (f"/api/streams/{sid}/series?{q}", f"/api/streams/{sid}/bitrates?{q}") + ((f"/api/streams/{sid}/srt?{q}",) if sid in srt else ()):
                    n += 1
                    compare(ref, p, path, bad)
    check(not bad, f"{a.mode}: {n} closed-window queries equal (status, Content-Type, bytes) over {len(streams)} streams", "; ".join(bad[:5]))
    # live bitrate windows
    live_bad = []
    for sid in streams:
        for span in (300, 1800):
            until = time.time()
            q = f"since={max(until - span, window_start + 1)!r}&until={until!r}"   # rows older than the bridge window_start are not in PG by design (no backfill): clamp (D2 was this)
            s1, _, b1 = get(ref, f"/api/streams/{sid}/bitrates?{q}")
            s2, _, b2 = get(p, f"/api/streams/{sid}/bitrates?{q}")
            if s1 != 200 or s2 != 200:
                live_bad.append(f"{sid} {span}: status {s1}/{s2}")
                continue
            d1, d2 = json.loads(b1), json.loads(b2)
            if (d1["resolution_s"], d1["names"], d1["other_pids"]) != (d2["resolution_s"], d2["names"], d2["other_pids"]):
                live_bad.append(f"{sid} {span}: resolution/names/other_pids differ")
                continue
            cut = until - 2
            m1 = {s["t"]: s for s in d1["samples"] if s["t"] < cut}
            m2 = {s["t"]: s for s in d2["samples"] if s["t"] < cut}
            if set(m1) != set(m2) or any(m1[t] != m2[t] for t in m1):
                live_bad.append(f"{sid} {span}: samples differ ({len(set(m1) ^ set(m2))} t values)")
    check(not live_bad, f"{a.mode}: live /bitrates windows (5 min, 30 min) equal except the newest 2 s", "; ".join(live_bad[:5]))
    # G17 /api/metrics
    mbad = []
    qs = ["", "?limit=1", "?limit=5000", "?limit=0", "?limit=-1&stream_id=" + (streams[0] if streams else "x"), "?limit=abc", "?since=abc",
          "?stream_id=" + (streams[0] if streams else "x") + "&limit=7", f"?since={time.time() - 3600!r}&limit=50", "?stream_id=", "?stream_id=nope", "?limit=999999"]
    for sid in streams[:4]:
        qs += [f"?stream_id={sid}&limit=3", f"?stream_id={sid}&since={time.time() - 600!r}&limit=11"]
    qs = qs[:20]
    for q in qs:
        a1 = get(ref, "/api/metrics" + q)
        a2 = get(p, "/api/metrics" + q)
        if a1[0] != a2[0] or (a1[0] != 200 and a1 != a2):
            mbad.append(f"{q}: {a1[0]}/{a2[0]}")
        elif a1[0] == 200 and a1[1] != a2[1]:
            mbad.append(f"{q}: content type")
        elif a1[0] == 200:
            # newest rows move while we compare: compare the rows both answers hold with ts below now - 5 s
            r1, r2 = json.loads(a1[2]), json.loads(a2[2])
            cut = time.time() - 5
            k1 = {(r["stream_id"], r["ts"]): r for r in r1 if r["ts"] < cut}
            k2 = {(r["stream_id"], r["ts"]): r for r in r2 if r["ts"] < cut}
            common = set(k1) & set(k2)
            if any(k1[k] != k2[k] or list(k1[k]) != list(k2[k]) for k in common):
                mbad.append(f"{q}: row values or key order differ")
            elif len(r1) != len(r2) and "limit" not in q:
                mbad.append(f"{q}: {len(r1)} vs {len(r2)} rows")
    check(not mbad, f"{a.mode}: {len(qs)} /api/metrics queries equal (G17)", "; ".join(mbad[:5]))
    finish()


main()
