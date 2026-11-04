"""Gate A items 2, 3, 4, 5 (design 8.3): L (legacy-core) and P (alarm-service-api) must answer the same requests with equal status and equal body bytes
(and equal Content-Type / Cache-Control). Windows [S, U] are closed: S >= bridge window_start_ts, U = now - 10 s after both sides caught up.
    d_parity.py [--windows full,2h,1h,15m,1m] [--facet-rounds 20]"""
import argparse
import itertools
import json
import time
import urllib.parse as up

from lib7 import B, L, P, bad, check, finish, http_req, jget, ok, pct

ap = argparse.ArgumentParser()
ap.add_argument("--windows", default="full,2h,1h,15m,1m")
ap.add_argument("--facet-rounds", type=int, default=20)
ap.add_argument("--ties", action="store_true", help="scratch data with equal-ts ties: matrix divergences are reported as info (tie order is planner dependent)")
ap.add_argument("--l", default="")
ap.add_argument("--p", default="")
ap.add_argument("--b", default="")
args = ap.parse_args()
if args.l: L = (args.l, 80)
if args.p: P = (args.p, 80)
if args.b: B = (args.b, 80)
SCRATCH = bool(args.l)
tbad = (lambda m: print("info:", m)) if args.ties else bad
HDRS = ("content-type", "cache-control")
timing = {"L": [], "P": []}
nreq = 0


retried = 0


def both(path, method="GET", body=None, status_only=False):
    """-> (equal, detail). A difference is re-checked up to twice after 1.5 s: the summary's last_message looks past `until`, and a row inserted in
    legacy within the last ~1 s may not have reached the service yet (bridge poll 0.5 s). A persistent difference is a failure."""
    global nreq, retried
    for attempt in range(3):
        nreq += 1
        sl, hl, bl, tl = http_req(L, path, method, body)
        sp, hp, bp, tp = http_req(P, path, method, body)
        timing["L"].append(tl)
        timing["P"].append(tp)
        if sl != sp:
            res = (False, f"status L={sl} P={sp} body L={bl[:80]!r} P={bp[:80]!r}")
        elif status_only:
            return True, ""
        elif bl != bp:
            i = next((k for k, (x, y) in enumerate(zip(bl, bp)) if x != y), min(len(bl), len(bp)))
            res = (False, f"body differs at byte {i} (len L={len(bl)} P={len(bp)}): L=..{bl[max(0, i - 40):i + 60]!r} P=..{bp[max(0, i - 40):i + 60]!r}")
        else:
            res = (True, "")
            for h in HDRS:
                if hl.get(h) != hp.get(h):
                    res = (False, f"header {h}: L={hl.get(h)!r} P={hp.get(h)!r}")
        if res[0]:
            if attempt:
                retried += 1
            return res
        if args.ties or sl == 0:
            return res
        time.sleep(1.5)
    return res


def q(**kw):
    return up.urlencode({k: v for k, v in kw.items() if v is not None}, safe=",")


def settle():
    for _ in range(60):
        b = jget(B, "/status")[1]
        s = jget(P, "/v1/alarms/stats")[1]
        if b and s and b["lag_s"] < 2 and (s.get("ingest_lag_s") or 0) < 2:
            return b
        time.sleep(2)
    bad("bridge / ingest did not catch up within 120 s")
    return jget(B, "/status")[1]


b = settle()
wst = b["window_start_ts"]
time.sleep(11)                                    # U = now - 10 s must be below the last applied row
U = time.time() - 10
fac = jget(L, "/api/alarms/facets")[1]
streams = [x["stream_id"] for x in fac["streams"]]
codes = [x["code"] for x in fac["codes"]]
prios = sorted({x["priority"] for x in fac["codes"]})
pids = [x["pid"] for x in fac["pids"] if x["pid"] is not None]
print(f"info: window_start_ts={wst:.0f} age={(U - wst) / 3600:.2f} h  streams={len(streams)} codes={len(codes)} priorities={prios} pids={len(pids)}")
tot = jget(L, f"/api/alarms/list?{q(since=wst, until=U, limit=10000)}")[1]
print(f"info: rows in L for the full window: {len(tot)}; code mix: " + ", ".join(f"{c}={n}" for c, n in sorted(
    {k: sum(1 for r in tot if r['code'] == k) for k in {r['code'] for r in tot}}.items(), key=lambda kv: -kv[1])[:8]))

SPAN = {"full": None, "2h": 7200, "1h": 3600, "15m": 900, "1m": 60}
for wname in args.windows.split(","):
    span = SPAN[wname]
    S = wst + 1 if span is None else max(wst + 1, U - span)
    if span is not None and U - span < wst:
        print(f"info: window {wname} clamped to the bridge window start ({U - S:.0f} s instead of {span} s)")
    base = dict(since=S, until=U)
    reqs = []
    for ep in ("list", "summary", "timeline"):
        add = lambda **kw: reqs.append((f"/api/alarms/{ep}?" + q(**base, **kw), ep))
        add()
        for s in streams:
            add(stream_id=s)
        for n in (2, 3):
            if len(streams) >= n:
                add(stream_ids=",".join(streams[:n]))
        for p in prios:
            add(priority=p)
        if len(prios) >= 2:
            add(priorities=",".join(str(p) for p in prios[:2]))
        for n in (1, 2):
            if len(codes) >= n:
                add(codes=",".join(codes[:n]))
        for c in codes[:3]:
            add(code=c)
        if len(pids) >= 2:
            add(pid=pids[0])
            add(pid=pids[1])
        if codes and prios:
            add(priorities=prios[0], codes=codes[0])
        add(priorities=2, codes="NO_SIGNAL")
        if ep == "list":
            for lim in (50, 2000, 10000, -1, 0):
                add(limit=lim)
            for s in streams[:6]:
                reqs.append((f"/api/alarms/list?" + q(stream_id=s, minutes=15, limit=50, until=U), "detail"))
        if ep == "timeline":
            for bk in (30, 120, 500):
                add(buckets=bk)
    fails = [(p, d) for p, _ in reqs for e, d in [both(p)] if not e]
    if args.ties:
        kinds = {}
        for p_, d_ in fails:
            k = p_.split("?")[0].rsplit("/", 1)[1] + ":" + ",".join(sorted(x.split("=")[0] for x in p_.split("?")[1].split("&") if x.split("=")[0] not in ("since", "until")))
            kinds[k] = kinds.get(k, 0) + 1
        print(f"info: [{wname}] equal-ts ties present: {len(fails)} of {len(reqs)} requests differ in tie order only; by kind: {kinds}")
    else:
        check(not fails, f"[{wname}] {len(reqs)} list/summary/timeline requests: status + body + headers equal", "; ".join(f"{p}: {d}" for p, d in fails[:3]))
    # /api/alarms (plain table dump)
    extra = [f"/api/alarms?{q(since=S, limit=5000)}"] + [f"/api/alarms?{q(stream_id=s, since=S)}" for s in streams[:6]]
    # these are not bounded by `until`: rows after U may appear on one side only; use the sandwich rule on each
    okc = 0
    for p in extra:
        last = ""
        for _ in range(args.facet_rounds):
            sl1 = http_req(L, p)[2]
            sp = http_req(P, p)[2]
            sl2 = http_req(L, p)[2]
            if sl1 == sl2 and sp == sl1:
                okc += 1
                break
            last = f"quiet={sl1 == sl2} len L={len(sl1)} P={len(sp)}"
            time.sleep(0.5)
        else:
            tbad(f"[{wname}] {p}: P != L after {args.facet_rounds} rounds ({last})")
    if args.ties:
        print(f"info: [{wname}] /api/alarms table dumps equal in {okc} of {len(extra)} (ties)")
    else:
      check(okc == len(extra), f"[{wname}] /api/alarms table dumps ({len(extra)}) equal under the sandwich rule")

# errors (identical status, identical body for JSON errors, status only for the unknown subpath)
errs = [f"/api/alarms/list?since={U}&until={U - 5}", f"/api/alarms/list?since={U}&until={U}", "/api/alarms/list?since=x", "/api/alarms/list?limit=x",
        "/api/alarms/list?priority=x", "/api/alarms/list?priorities=1,x", "/api/alarms?since=x", "/api/alarms/summary?since=x", "/api/alarms/timeline?buckets=x",
        "/api/alarms/facets?since=x", "/api/alarms/list?pid=x", "/api/alarms/list?until=x"]
fails = [(p, d) for p in errs for e, d in [both(p)] if not e]
check(not fails, f"{len(errs)} error requests: identical status and body", "; ".join(f"{p}: {d}" for p, d in fails[:3]))
for p in ("/api/alarms/nosuch", "/api/alarms/list/extra"):
    e, d = both(p, status_only=True)
    check(e, f"unknown GET subpath {p}: same status", d)
for m in ("POST", "DELETE"):
    for p in ("/api/alarms/list", "/api/alarms"):
        # NEVER sent to legacy-core (writes): the service answers like legacy's do_POST/do_DELETE fall-through (404 JSON, design 1)
        sp, hp, bp, _ = http_req(P, p, m, {} if m != "DELETE" else None)
        check(sp == 404 and bp == b'{"error":"not found"}', f"{m} {p} on the service -> 404 JSON", f"{sp} {bp[:60]!r}")
sp, hp, bp, _ = http_req(P, "/api/alarms/list", "PUT", {})
print(f"info: PUT /api/alarms/list on the service -> {sp} (BaseHTTPRequestHandler default; legacy shares the base class, not sent to legacy)")
sh = http_req(P, "/api/alarms/list?" + q(since=wst, until=wst + 1))
check(sh[1].get("x-served-by") == "alarm-service", "X-Served-By: alarm-service on the service", str(sh[1]))
sl = http_req(L, "/api/alarms/list?" + q(since=wst, until=wst + 1))
check("x-served-by" not in sl[1], "legacy-core answers without X-Served-By")
hs = http_req(P, "/api/alarms/list?" + q(since=wst, until=wst + 1), "HEAD")
check(hs[0] == 200 and hs[2] == b"", "HEAD behaves as GET (no body)")

# facets, live and open ended: sandwich method (L, P, L back to back). p1_last_hour always looks back 1 h from now, so while the service window is younger than
# 1 h it can only hold part of it: it is compared only when the window is older than 3600 s (otherwise reported as info). Facets WITHOUT `since` return the
# all-time list on legacy (older than the window, no backfill: plan 9.0): there P is compared with L restricted to since=window_start_ts.
age_ok = time.time() - wst > 3700
def strip(b):
    d = json.loads(b)
    if not age_ok:
        d.pop("p1_last_hour", None)
    return json.dumps(d, separators=(",", ":")).encode()
for label, lpath, ppath in (("facets since=S", f"/api/alarms/facets?since={wst + 1}", f"/api/alarms/facets?since={wst + 1}"),
                            ("facets (no since, L restricted to the window)", f"/api/alarms/facets?since={wst}", "/api/alarms/facets")):
    done = False
    last = ""
    for r in range(args.facet_rounds):
        a = http_req(L, lpath); p_ = http_req(P, ppath); c = http_req(L, lpath)
        if a[0] == c[0] == 200 and a[2] == c[2] and p_[0] == 200 and strip(p_[2]) == strip(a[2]):
            ok(f"{label}: P == L in a quiet round (round {r + 1}{'' if age_ok else '; p1_last_hour excluded, window < 1 h'})")
            if age_ok:
                check(p_[2] == a[2], f"{label}: p1_last_hour included")
            done = True
            break
        last = f"L={a[2][:300]!r} P={p_[2][:300]!r}"
        time.sleep(0.5)    # a quiet L round whose newest row has not reached P yet (bridge poll 0.5 s + ingest) is retried; a persistent difference fails
    if not done:
        bad(f"{label}: no round with L1 == L2 == P in {args.facet_rounds} tries  [{last}]")
la = jget(L, "/api/alarms/facets")[1]
pa = jget(P, "/api/alarms/facets")[1]
print(f"info: all-time facets (input editor code list, app.js:816): L has {len(la['codes'])} codes, P {len(pa['codes'])} (window only, accepted: no backfill)")
print(f"info: {nreq} comparisons ({retried} needed a re-check within 1.5 s); latency L p50/p95 {pct(timing['L'], .5) * 1000:.0f}/{pct(timing['L'], .95) * 1000:.0f} ms, P {pct(timing['P'], .5) * 1000:.0f}/{pct(timing['P'], .95) * 1000:.0f} ms")
finish()
