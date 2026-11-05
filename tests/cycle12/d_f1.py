"""F1: probe-gateway 1.1.0 against a blackholed NATS (scratch gateway pod, NetworkPolicy on that pod only). Usage: d_f1.py <phase> <gateway pod ip> <source id>
phases: baseline (200), blackhole (requests issued right after the policy: 503 within verb timeout + 1 s), stale (after >= 35 s: 503 in < 100 ms), recovered, legacy (legacy-engine traffic + /readyz stay up)."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
phase, ip, SID = sys.argv[1], sys.argv[2], sys.argv[3]
GW = f"http://{ip}:8080"
BUSDOWN = b"probe command bus is unavailable; try again"

def cmd(verb, args=None, timeout=30):
    return http_get(GW, f"/v1/probe/{SID}/{verb}", method="POST", body=json.dumps({"args": args or {}}).encode(), headers={"Content-Type": "application/json"}, timeout=timeout)

if phase == "baseline":
    for verb in ("state", "pidstats"):
        s, h, d, ms = cmd(verb, {"seconds": 10} if verb == "pidstats" else {})
        check(f"baseline {verb}: 200 ({ms:.0f} ms)", s == 200, f"{s} {d[:100]!r}")
if phase == "blackhole":
    for verb, bound in (("state", 3.5), ("pidstats", 11.5), ("thumbnail", 6.5)):
        s, h, d, ms = cmd(verb, {"seconds": 10} if verb == "pidstats" else {})
        check(f"blackhole {verb}: 503 'probe command bus is unavailable; try again' in {ms / 1000:.1f} s (bound: verb timeout + 1 s = {bound - 0.5:.1f} s, +0.5 s margin)", s == 503 and BUSDOWN in d and ms / 1000 <= bound, f"{s} {d[:100]!r} {ms:.0f} ms")
if phase == "stale":
    worst = 0
    for verb in ("state", "pidstats", "thumbnail"):
        s, h, d, ms = cmd(verb, {"seconds": 10} if verb == "pidstats" else {})
        worst = max(worst, ms)
        check(f"stale client {verb}: 503 in {ms:.0f} ms (< 100 ms)", s == 503 and BUSDOWN in d and ms < 100, f"{s} {d[:100]!r} {ms:.0f} ms")
    s, h, d, ms = http_get(GW, "/v1/in-use?path=" + "/var/lib/streamscope/captures/" + SID + "-20260101-000000-x.ts")
    check(f"in-use checker with the bus down: 503 ({ms:.0f} ms)", s == 503, f"{s} {d[:100]!r}")
if phase == "legacy":
    s, h, d, ms = http_get(GW, "/api/streams/hallmark/pidstats?seconds=10")
    check(f"legacy-engine pass-through keeps flowing: 200 from legacy-core ({ms:.0f} ms)", s == 200 and h.get("x-si-upstream") == "legacy-core", f"{s} {h.get('x-si-upstream')}")
    s, h, d, ms = http_get(GW, "/readyz")
    check("/readyz stays 200 without NATS", s == 200, str(s))
    s, h, d, ms = http_get(GW, "/metrics")
    m = [l for l in d.decode().splitlines() if l.startswith("gateway_nats_total")]
    info("  " + " | ".join(m)[:300])
    check("gateway_nats_total{outcome=\"bus_down\"} counted", any('bus_down' in l and not l.endswith(" 0") for l in m), str(m)[:200])
if phase == "recovered":
    t0 = time.time()
    ok_at = None
    for _ in range(60):
        s, h, d, ms = cmd("state")
        if s == 200:
            ok_at = time.time() - t0
            break
        time.sleep(1)
    check(f"after unblocking, commands answer 200 again (first success after {ok_at if ok_at is None else round(ok_at, 1)} s)", ok_at is not None and ok_at < 30)
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
