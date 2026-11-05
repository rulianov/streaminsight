"""Read-only parity of staging legacy-core vs the production monolith: GET /api/status only (status, key set of every input, ids, timing p50/p95 over N requests each, 1 request per 0.5 s)."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
PROD = "http://192.0.2.159"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 20
tl, tp = [], []
for _ in range(N):
    s1, h1, d1, m1 = http_get(L, "/api/status"); s2, h2, d2, m2 = http_get(PROD, "/api/status")
    if s1 == 200 and s2 == 200:
        tl.append(m1); tp.append(m2)
    time.sleep(0.5)
sl, jl, _ = jget(L, "/api/status"); sp, jp, _ = jget(PROD, "/api/status")
check("status codes equal (200/200)", sl == 200 and sp == 200, f"{sl}/{sp}")
sl_, sp_ = jl["streams"], jp["streams"]
ids_l, ids_p = sorted(x["id"] for x in sl_), sorted(x["id"] for x in sp_)
info(f"  staging inputs {len(ids_l)}, production inputs {len(ids_p)}; only on production: {sorted(set(ids_p) - set(ids_l))}")
check("every staging input id exists on production", set(ids_l) <= set(ids_p))
kl, kp = set().union(*[set(x) for x in sl_]), set().union(*[set(x) for x in sp_])
check("input object key sets equal", kl == kp, f"only staging {sorted(kl - kp)}, only production {sorted(kp - kl)}")
pm = {x["id"]: x for x in sp_}
for x in sl_:
    y = pm.get(x["id"])
    if not y:
        continue
    diffs = [k for k in ("url", "interface", "enabled", "capture_seconds", "srt_latency_ms", "link_mode", "encryption_bits", "rist_buffer_ms", "expected_bitrate_bps", "bitrate_tolerance_percent") if x.get(k) != y.get(k)]
    if diffs:
        info(f"  config field differences {x['id']}: {diffs}")
    bl, bp = (x.get("metrics") or {}).get("bitrate_bps") or 0, (y.get("metrics") or {}).get("bitrate_bps") or 0
    if bl and abs(bl - bp) / bl > 0.02:
        info(f"  bitrate differs {x['id']}: staging {bl / 1e6:.2f} Mb/s production {bp / 1e6:.2f} Mb/s")
info(f"  /api/status timing over {len(tl)} pairs: staging p50/p95 {pct(tl, 50):.1f}/{pct(tl, 95):.1f} ms, production p50/p95 {pct(tp, 50):.1f}/{pct(tp, 95):.1f} ms")
print(f"-- {PASSED} passed, {FAILED} failed")
