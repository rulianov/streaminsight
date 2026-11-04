"""G10 helper: d_failure.py <check> <scratch registry pod ip> : one named probe of the scratch mirror registry (printing PASS/FAIL lines)."""
import json, sys, time
sys.path.insert(0, "/work")
from lib11 import *
name, ip = sys.argv[1], sys.argv[2]
M = f"http://{ip}:8080"
NEW = {"id": "si11-m1", "name": "failure probe", "url": "srt://192.0.2.66:9000", "enabled": False}
def rows(r):
    try: return sorted(x["id"] for x in rows_of(r.body))
    except Exception as e: return [f"<{type(e).__name__}>"]
if name == "baseline":
    r = req(M, "GET", "/api/inputs/export?format=xlsx"); fake = rows(r)
    check(f"scratch mirror registry exports the CACHE (5 fake rows, follower fresh): {len(fake)} rows", r.status == 200 and len(fake) == 5 and fake[0].startswith("si11-f"), f"{r.status} {fake[:3]}")
    r = req(M, "POST", "/api/streams", NEW)
    check("write forwarded to the REAL legacy (scratch input, disabled): 201 and X-SI-Mirror: pending (the scratch follower does not track legacy)", r.status == 201 and r.headers.get("x-si-mirror") == "pending", f"{r.status} {r.headers.get('x-si-mirror')} {r.text()[:80]}")
    check("the input exists in legacy", "si11-m1" in scratch_ids(L))
    delete_input("si11-m1", L)
elif name == "legacy-down":
    t0 = time.time(); r = req(M, "POST", "/api/streams", NEW, timeout=30); dt = time.time() - t0
    check(f"legacy unreachable: write answers 503 'legacy-core is unavailable; try again' in {dt:.1f} s", r.status == 503 and r.json() == {"error": "legacy-core is unavailable; try again"} and dt < 10, f"{r.status} {r.text()[:90]} {dt:.1f}")
    check("nothing was created in legacy (and none of the scratch CRs changed)", "si11-m1" not in scratch_ids(L))
    for m, p in (("DELETE", "/api/streams/si11-m1"), ("POST", "/api/streams/si11-m1/enabled")):
        r = req(M, m, p, {"enabled": False} if m == "POST" else None)
        check(f"{m} {p} with legacy unreachable: 503 same text", r.status == 503 and r.json() == {"error": "legacy-core is unavailable; try again"}, f"{r.status} {r.text()[:90]}")
    r = req(M, "GET", "/api/inputs/export?format=xlsx"); fake = rows(r)
    check("export is still served from the cache while the follower heartbeat is fresh (5 rows)", r.status == 200 and len(fake) == 5, f"{r.status} {fake[:3]}")
    r = req(M, "GET", "/v1/sources"); check("GET /v1/sources works (cache)", r.status == 200 and len(r.json()["sources"]) == 5)
    check("/readyz is true (legacy is not a readiness condition)", req(M, "GET", "/readyz").status == 200)
    check("/healthz is true", req(M, "GET", "/healthz").status == 200)
    r = req(M, "DELETE", "/v1/sources/si11-f0000/history"); check("history fan-out with legacy unreachable: 502 'legacy-core is unavailable; nothing was deleted'", r.status == 502 and "legacy-core is unavailable; nothing was deleted" in r.text(), f"{r.status} {r.text()[:120]}")
    r = req(M, "DELETE", "/v1/sources/si11-nope/history"); check("fan-out unknown id: 400 'unknown input'", r.status == 400 and r.json() == {"error": "unknown input"}, f"{r.status} {r.text()[:100]}")
    m = req(M, "GET", "/v1/sources/-/mirror").json(); check("mirror state still reports informer_synced and a fresh heartbeat", m["informer_synced"] and m["heartbeat_age_s"] < 15, str(m)[:150])
elif name == "follower-stale":
    r = req(M, "GET", "/api/inputs/export?format=xlsx"); ids = rows(r)
    check(f"follower heartbeat stale (> 30 s): export is FORWARDED to legacy ({len(ids)} rows = staging's 13 inputs)", r.status == 200 and len(ids) == 13 and "hbo" in ids, f"{r.status} {ids[:3]}")
    r = req(M, "GET", "/v1/sources"); check("GET /v1/sources answers from the cache with X-SI-Mirror: stale", r.status == 200 and r.headers.get("x-si-mirror") == "stale", f"{r.status} {r.headers.get('x-si-mirror')}")
    met = metrics_of(M); check("metric registry_follower_stale is 1", any(k.startswith("registry_follower_stale") and v == 1 for k, v in met.items()), str({k: v for k, v in met.items() if "stale" in k}))
elif name == "follower-fresh":
    r = req(M, "GET", "/api/inputs/export?format=xlsx"); ids = rows(r)
    check("follower back: export served from the cache again (5 rows)", r.status == 200 and len(ids) == 5, f"{len(ids)}")
elif name == "api-down":
    r = req(M, "GET", "/v1/sources"); check("API server unreachable: reads still answer from the last cache (5 sources)", r.status == 200 and len(r.json()["sources"]) == 5, f"{r.status}")
    check("/readyz stays true once synced", req(M, "GET", "/readyz").status == 200)
    r = req(M, "POST", "/api/streams", NEW)
    check("write still goes to legacy (authoritative): 201 with X-SI-Mirror: pending", r.status == 201 and r.headers.get("x-si-mirror") == "pending", f"{r.status} {r.headers.get('x-si-mirror')} {r.text()[:80]}")
    delete_input("si11-m1", L)
elif name == "not-ready":
    r = req(M, "GET", "/readyz"); check("pod restarted while the API server is unreachable: /readyz 503 (informer not synced)", r.status == 503, str(r.status))
    check("/healthz still 200 (process alive)", req(M, "GET", "/healthz").status == 200)
elif name == "ready":
    ok_ = wait_for(lambda: req(M, "GET", "/readyz").status == 200, 40, 1)
    check("API server reachable again: /readyz becomes 200", bool(ok_))
    check("5 sources served after the relist", len(req(M, "GET", "/v1/sources").json()["sources"]) == 5)
sys.exit(finish())
