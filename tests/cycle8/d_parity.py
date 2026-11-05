"""Gate A 10.4: the 20 recorded filter queries + errors + a seeded random matrix, issued to P (scte35-service-api), R (baseline streamscope on a scratch SQLite loaded with exactly the
in-scope rows) and L (legacy-core) -- GET and HEAD only, nothing is sent to legacy-core that writes. "Identical" = same status, same raw body bytes, same Content-Type / Cache-Control.
  real mode    : d_parity.py real --r si8s-ref [--windows full,6h,1h,15m]
                 R is (re)loaded with the legacy rows of L (GET /api/scte35?since=window_start_ts, data re-serialised: json.dumps round-trips, checked by d_counts.py) + P's native rows (/v1/scte35/events?origin=analysis, all pages).
                 P = R always; P = L when R's answer holds no native row (closed queries).
  scratch mode : d_parity.py scratch --l si8s-legacy --p si8s-api   P = L for every query (the scratch pipeline holds no native rows, the writer is stopped first)."""
import argparse
import json
import random
import time
import urllib.parse as up

from lib8 import B, L, P, bad, check, finish, http_req, jget, ok, pct

ap = argparse.ArgumentParser()
ap.add_argument("mode", choices=["real", "scratch"])
ap.add_argument("--r", default="")
ap.add_argument("--l", default="")
ap.add_argument("--p", default="")
ap.add_argument("--b", default="")
ap.add_argument("--windows", default="full,6h,1h,15m")
ap.add_argument("--random", type=int, default=150)
ap.add_argument("--facet-rounds", type=int, default=20)
args = ap.parse_args()
H = lambda h: (h if "." in h else f"{h}.streaminsight-staging.svc.cluster.local", 80)
BB = H(args.b) if args.b else B
if args.l:
    L = H(args.l)
if args.p:
    P = H(args.p)
R = H(args.r) if args.r else None
SCRATCH = args.mode == "scratch"
HDRS = ("content-type", "cache-control")
timing = {"L": [], "P": [], "R": []}
nreq = 0
skipped_L = 0
ncmp = 0
nbad = 0


def q(**kw):
    return up.urlencode({k: v for k, v in kw.items() if v is not None}, safe=",")


def diff(a, b, na, nb):
    sa, ha, ba, _ = a
    sb, hb, bb, _ = b
    if sa != sb:
        return f"status {na}={sa} {nb}={sb} body {na}={ba[:80]!r} {nb}={bb[:80]!r}"
    if ba != bb:
        i = next((k for k, (x, y) in enumerate(zip(ba, bb)) if x != y), min(len(ba), len(bb)))
        return f"body differs at byte {i} (len {na}={len(ba)} {nb}={len(bb)}): {na}=..{ba[max(0, i - 40):i + 60]!r} {nb}=..{bb[max(0, i - 40):i + 60]!r}"
    for h in HDRS:
        if ha.get(h) != hb.get(h):
            return f"header {h}: {na}={ha.get(h)!r} {nb}={hb.get(h)!r}"
    return ""


def get(t, name, path, method="GET"):
    global nreq
    nreq += 1
    r = http_req(t, path, method)
    timing[name].append(r[3])
    return r


def has_native(body):
    try:
        return any(x["id"] >= 10**9 for x in json.loads(body))
    except Exception:                                # noqa: BLE001
        return False


def cmp3(label, path, method="GET", with_l=True):
    global ncmp, nbad
    """P vs R (real) or P vs L (scratch); plus P vs L in real mode when the answer holds no native row. Re-checked up to twice (a row may be in flight)."""
    global skipped_L
    bad_msg = ""
    for attempt in range(3):
        rp = get(P, "P", path, method)
        if SCRATCH:
            rl = get(L, "L", path, method)
            bad_msg = diff(rp, rl, "P", "L")
        else:
            rr = get(R, "R", path, method)
            bad_msg = diff(rp, rr, "P", "R")
            if not bad_msg and with_l:
                if has_native(rr[2]):
                    skipped_L += 1
                else:
                    rl = get(L, "L", path, method)
                    bad_msg = diff(rp, rl, "P", "L") and "L: " + diff(rp, rl, "P", "L")
        if not bad_msg:
            ncmp += 1
            return True
        if rp[0] == 0 or attempt == 2:
            break
        time.sleep(1.5)
    nbad += 1
    bad(f"{label}: {path[:160]} -> {bad_msg}")
    return False


def settle():
    for _ in range(60):
        b = jget(BB, "/status")[1]
        s = jget(P, "/v1/scte35/stats")[1]
        if b and s and b["lag_s"] < 2 and (s.get("ingest_lag_s") or 0) < 2:
            return b
        time.sleep(2)
    bad("bridge / ingest did not catch up within 120 s")
    return jget(BB, "/status")[1] or {}


def load_r():
    sl, lst = jget(L, f"/api/scte35?{q(since=wst, limit=10000)}")
    rows = [[x["id"], x["ts"], x["stream_id"], x["command"], x["event_id"], x["pts_time"], json.dumps(x["data"])] for x in (lst or [])]
    nat, before = [], None
    while True:
        s, d = jget(P, "/v1/scte35/events?" + q(origin="analysis", limit=10000, before=before))
        if s != 200:
            bad(f"P /v1/scte35/events -> {s}")
            return 0, 0
        nat += [[x["id"], x["ts"], x["stream_id"], x["command"], x["event_id"], x["pts_time"], json.dumps(x["data"])] for x in d["items"]]
        before = d.get("next")
        if not before:
            break
    s, h, b, _ = http_req(R, "/ctl/load", "POST", rows + nat, timeout=120)
    check(s == 200, f"R loaded with {len(rows)} legacy + {len(nat)} native rows", b[:100])
    return len(rows), len(nat)


if SCRATCH:
    wst, U = 0, time.time() - 5
    S0 = 0
else:
    b = settle()
    wst = b["window_start_ts"]
    time.sleep(11)
    U = time.time() - 10
    S0 = wst + 1
    nl, nn = load_r()
    print(f"info: window_start_ts={wst:.0f} age={(U - wst) / 3600:.2f} h; R holds {nl} legacy + {nn} native rows")

# --- values for the filter queries, taken from the data actually present (R in real mode, L in scratch mode)
src = L if SCRATCH else R
allrows = jget(src, f"/api/scte35?{q(since=S0, until=U, limit=10000)}")[1] or []
legacy = [r for r in allrows if r["id"] < 10**9]
print(f"info: rows in the window: {len(allrows)} ({len(legacy)} legacy)")
if not legacy:
    print("info: no legacy row in the window yet: the filter values fall back to constants (answers are mostly empty lists)")
hall = [r for r in legacy if r["stream_id"] == "hallmark"] or legacy
stream = hall[0]["stream_id"] if hall else "hallmark"
nat_streams = sorted({r["stream_id"] for r in allrows if r["id"] >= 10**9})
F = nat_streams[0] if nat_streams else "file:none.ts"
X = next((r["event_id"] for r in legacy if r["event_id"] is not None), 1)
pids = sorted({r["data"].get("pid") for r in legacy if isinstance(r["data"].get("pid"), int)}) or [1010]
labels = sorted({f"{d.get('segmentation_type_hex','')} {d.get('segmentation_type','')}".strip() for r in legacy for d in r["data"].get("descriptors") or [] if d.get("tag") == 2})
seg_hex = (labels[0].split()[0] if labels else "0x34")
seg_word = (labels[0].split(" ", 1)[1].lower()[:7] if labels and " " in labels[0] else "chapter")
cmds = sorted({r["command"] for r in legacy}) or ["time_signal", "splice_insert"]
streams = sorted({r["stream_id"] for r in legacy}) or ["hallmark"]

SPAN = {"full": None, "6h": 21600, "1h": 3600, "15m": 900}
for wname in args.windows.split(","):
    span = SPAN[wname]
    S = S0 if span is None else max(S0, U - span)
    base = dict(since=S, until=U)
    print(f"info: window {wname}: {U - S:.0f} s")
    Q = [("Q1", q(**base)), ("Q3", q(since=max(S, U - 3600), until=U)), ("Q4", q(stream_id=stream, **base))]
    Q += [("Q6", q(command="time_signal", **base)), ("Q7", q(command="splice_insert", **base)), ("Q8", q(pid=pids[0], **base)),
          ("Q9", q(pid=pids[-1], command=cmds[0], **base)), ("Q10", q(event_id=X, **base)), ("Q11", q(segmentation=seg_hex, **base)),
          ("Q12", q(segmentation=seg_word, **base)), ("Q13", q(out_of_network=1, **base)), ("Q14", q(out_of_network=0, immediate=0, **base)),
          ("Q15", q(immediate=1, **base)), ("Q16", q(q="CUEI", **base)), ("Q17", q(q="provider placement", **base)), ("Q18a", q(q="%_\\", **base)),
          ("Q18b", q(q="_", **base)), ("Q19a", q(crc_bad=1, **base)),
          ("Q19b", q(stream_id=stream, command="time_signal", pid=pids[0], segmentation="end", out_of_network=0, limit=50, **base)),
          ("Q20a", q(limit=50, **base)), ("Q20b", q(limit=10000, **base)), ("Q20c", q(limit=0, **base)), ("Q20d", q(limit=-1, **base)), ("Q20e", q(pid=pids[0], limit=0, **base))]
    for name, qs in Q:
        if cmp3(f"{wname}/{name}", "/api/scte35?" + qs + ("" if "limit" in qs else "&limit=2000")):
            pass
    # case variants of stream ids / commands, upper-case q: ASCII folding
    for s_ in streams[:4]:
        cmp3(f"{wname}/stream", "/api/scte35?" + q(stream_id=s_, **base))
        cmp3(f"{wname}/stream-case", "/api/scte35?" + q(stream_id=s_.upper(), **base))
    print(f"info: window {wname}: {len(Q)} recorded queries + stream variants issued")

# open-ended: Q2 (UI default All time), Q5 (native stream), facets: two P reads around R, accepted when P did not move
def open_ended(label, path):
    for rd in range(args.facet_rounds):
        s1 = (jget(P, "/v1/scte35/stats")[1] or {}).get("last_seq")
        a = get(P, "P", path)
        if not SCRATCH:
            nl_, nn_ = load_r()
        r2 = get(L if SCRATCH else R, "L" if SCRATCH else "R", path)
        c = get(P, "P", path)
        s2 = (jget(P, "/v1/scte35/stats")[1] or {}).get("last_seq")
        if a[2] == c[2] and s1 == s2:
            m = diff(a, r2, "P", "L" if SCRATCH else "R")
            return check(not m, f"{label}: P = {'L' if SCRATCH else 'R'} (round {rd + 1})", m)
        time.sleep(2)
    bad(f"{label}: no quiet round in {args.facet_rounds}")


open_ended("Q2 all time", "/api/scte35?limit=2000")
open_ended("Q5 native/other stream", "/api/scte35?" + q(stream_id=F))
open_ended("facets", "/api/scte35/facets")
if SCRATCH:
    cmp3("facets", "/api/scte35/facets")

# errors, identical on P and R (L too for GET/HEAD)
ERR = ["since=x", "until=x", "event_id=x", "limit=x", "pid=x", f"stream_id=nonexistent&pid=x", "since=nan", "until=nan", "event_id=99999999999999999999",
       "since=inf", "until=-inf", "limit=-5", "q=%00", "stream_id=%00", "event_id=-1", "event_id=", "immediate=x", "segmentation=%25"]
for e in ERR:
    cmp3("error", "/api/scte35?" + e + (f"&since={S0}&until={U}" if "since" not in e and "until" not in e else ""))
cmp3("unknown subpath", "/api/scte35/x")
cmp3("trailing slash", "/api/scte35/")
cmp3("HEAD facets", "/api/scte35/facets", "HEAD")
cmp3("HEAD list", "/api/scte35?limit=1", "HEAD")
for m in ("POST", "DELETE", "PUT"):     # P vs R only: never sent to legacy-core
    rp = get(P, "P", "/api/scte35", m)
    rr = get(L if SCRATCH else R, "L" if SCRATCH else "R", "/api/scte35", m)
    check(rp[0] == rr[0] and rp[2] == rr[2], f"{m} /api/scte35 same status/body as the baseline ({rp[0]})", f"P={rp[0]} {rp[2][:60]!r} ref={rr[0]} {rr[2][:60]!r}")

# seeded random matrix
rng = random.Random(8)
for i in range(args.random):
    kw = {}
    kw["since"] = S0 + rng.random() * max(U - S0, 1) * 0.5 if rng.random() < 0.6 else S0
    kw["until"] = U if rng.random() < 0.7 else U - rng.random() * 600
    if rng.random() < .4: kw["stream_id"] = rng.choice(streams)
    if rng.random() < .3: kw["command"] = rng.choice(cmds)
    if rng.random() < .15: kw["event_id"] = X
    if rng.random() < .3: kw["pid"] = rng.choice(pids + [9999])
    if rng.random() < .2: kw["immediate"] = rng.choice(["0", "1", "x"])
    if rng.random() < .2: kw["out_of_network"] = rng.choice(["0", "1"])
    if rng.random() < .2: kw["segmentation"] = rng.choice([seg_hex, seg_word.upper(), "end", "start", " "])
    if rng.random() < .2: kw["q"] = rng.choice(["CUEI", "cuei", "pts", "_", "%", "hlmo", "\\"])
    if rng.random() < .1: kw["crc_bad"] = "1"
    kw["limit"] = rng.choice([2000, 10, 1, 0, -1, 7, 50, 10000])
    cmp3("random", "/api/scte35?" + q(**kw))

for n, v in timing.items():
    if v:
        print(f"info: timing {n}: n={len(v)} p50={pct(v, .5) * 1000:.1f} ms p95={pct(v, .95) * 1000:.1f} ms max={max(v) * 1000:.1f} ms")
check(nbad == 0 and ncmp > 0, f"{ncmp} request comparisons identical (status, raw body bytes, Content-Type, Cache-Control) between P and {'L' if SCRATCH else 'R'}", f"{nbad} differ")
print(f"info: {nreq} requests; {skipped_L} P=L comparisons skipped because the answer holds native rows")
finish()
