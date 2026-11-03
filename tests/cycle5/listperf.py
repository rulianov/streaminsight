# List latency L vs P with N files. argv: L P N_REQUESTS [conc]
L, P, N = sys.argv[1], sys.argv[2], int(sys.argv[3]); conc = int(sys.argv[4]) if len(sys.argv) > 4 else 1
import threading
def run(base):
    lat = []; lock = threading.Lock(); errs = [0]; per = N // conc
    def w():
        for _ in range(per):
            s, h, b, t = http_req(base, "/api/files")
            with lock:
                lat.append(t); errs[0] += (s != 200)
    ths = [threading.Thread(target=w) for _ in range(conc)]
    t0 = time.time(); [x.start() for x in ths]; [x.join() for x in ths]
    return lat, errs[0], time.time() - t0
sa = jget(L, "/api/files")[1]; sb = jget(P, "/api/files")[1]
n = len(sa["files"])
print(f"  files listed: L {n}, P {len(sb['files'])}")
for base in (L, P, L, P):          # warm-up and alternate so that cache warmth is symmetric
    http_req(base, "/api/files")
res = {}
for rnd in range(2):
    for nm, base in (("L", L), ("P", P)):
        lat, e, el = run(base); res.setdefault(nm, []).extend(lat)
        print(f"  round {rnd} {nm}: n={len(lat)} p50 {pctl(lat, .5)*1000:.0f} ms p95 {pctl(lat, .95)*1000:.0f} ms max {max(lat)*1000:.0f} ms errors {e} ({el:.1f}s)")
p95l, p95p = pctl(res["L"], .95), pctl(res["P"], .95)
print(f"  OVERALL L p50 {pctl(res['L'], .5)*1000:.0f} p95 {p95l*1000:.0f} ms | P p50 {pctl(res['P'], .5)*1000:.0f} p95 {p95p*1000:.0f} ms | ratio P/L p95 {p95p/p95l:.2f}")
check(n >= 2000, f"list has >= 2000 files ({n})")
check(p95p <= 1.5 * p95l, f"P p95 {p95p*1000:.0f} ms <= 1.5 x L p95 {p95l*1000:.0f} ms (ratio {p95p/p95l:.2f})")
la = {(f["name"], f["size"]) for f in sa["files"]}; lb = {(f["name"], f["size"]) for f in sb["files"]}
common = len(la & lb)
check(len(sa["files"]) == len(sb["files"]) == 2000 and common >= 1995, f"both stop at the legacy 2000-entry cut-off (unsorted branch); {common} of 2000 entries identical (the rest differ with directory order and the dangling out.ts symlink)", (len(sa["files"]), len(sb["files"]), common))
finish()
