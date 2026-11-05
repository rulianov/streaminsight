"""G regression: probe-gateway 1.1.0 legacy-engine paths equal legacy-core's (status, content type, body for deterministic paths, key sets for live ones), and the added latency
(p50/p95/p99 of G minus L, alternating requests, LAT_S seconds at LAT_RPS per side) stays at most 15 ms at p95. Bounded, in-cluster."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
secs, rps = float(sys.argv[1]), float(sys.argv[2])
old = int(time.time()) - 3 * 86400
def same(path):
    sl, hl, dl, _ = http_get(L, path)
    sg, hg, dg, _ = http_get(G, path)
    return sl == sg and hl.get("content-type") == hg.get("content-type") and dl == dg, f"L {sl} G {sg} {len(dl)}/{len(dg)} bytes"
for p in ("/api/streams/si12-nope/thumbnail", "/api/streams/si12-nope/pidstats", f"/api/streams/hbo/bitrates?since={old}&until={old + 600}", f"/api/streams/hbo/srt?since={old}&until={old + 600}",
          f"/api/streams/hbo/series?since={old}&until={old + 600}", "/api/streams/hbo/nothing", "/api/streams/a%20b/thumbnail", "/api/streams/hbo/pidstats?seconds=abc"):
    g, why = same(p)
    check(f"G equals L: GET {p[:60]}", g, why)
def keys(path):
    s, h, d, _ = http_get(L, path); l = (s, sorted(json.loads(d)) if d[:1] == b"{" else None)
    s, h, d, _ = http_get(G, path); g = (s, sorted(json.loads(d)) if d[:1] == b"{" else None)
    return l, g
for p in ("/api/streams/hbo/pidstats?seconds=60", "/api/streams/hallmark/pidstats?seconds=60"):
    l, g = keys(p)
    check(f"G shape equals L: {p}", l == g, f"{l} {g}")
# latency
dl, dg, errs = [], [], 0
t_end = time.time() + secs
i = 0
while time.time() < t_end:
    for sid in ("hbo", "hallmark"):
        p = f"/api/streams/{sid}/pidstats?seconds=10"
        s1, h1, d1, m1 = http_get(L, p)
        s2, h2, d2, m2 = http_get(G, p)
        if s1 == 200 and s2 == 200:
            dl.append(m1); dg.append(m2)
        else:
            errs += 1
    time.sleep(max(0, 2 / rps - 0.02))
add = [b - a for a, b in zip(dl, dg)]
info(f"  n={len(dl)} errors={errs}  L p50/p95/p99 = {pct(dl, 50):.1f}/{pct(dl, 95):.1f}/{pct(dl, 99):.1f} ms   G = {pct(dg, 50):.1f}/{pct(dg, 95):.1f}/{pct(dg, 99):.1f} ms")
info(f"  added latency p50/p95/p99 = {pct(add, 50):.1f}/{pct(add, 95):.1f}/{pct(add, 99):.1f} ms")
check("added latency p95 of the gateway <= 15 ms", pct(dg, 95) - pct(dl, 95) <= 15, f"{pct(dg, 95) - pct(dl, 95):.1f}")
check("no errors during the latency run", errs == 0, str(errs))
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
