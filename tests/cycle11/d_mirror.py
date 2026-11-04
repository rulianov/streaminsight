"""G2 mirror correctness (staging, after the seed) + mirror lag. Reads legacy's export (L) and the registry's CR cache (R /v1/sources); compares numerically
per field and prints only ids and field NAMES on differences, never values."""
import json, sys, time
sys.path.insert(0, "/work")
from lib11 import *
EDITS = int(sys.argv[1]) if len(sys.argv) > 1 else 20
rows = streams_via(L)
src = req(R, "GET", "/v1/sources")
items = src.json()["sources"]
check(f"R /v1/sources lists {len(items)} sources = {len(rows)} legacy inputs", len(items) == len(rows) == 13, f"{len(items)}/{len(rows)}")
check("order of /v1/sources equals legacy's input order", [i["id"] for i in items] == [r["id"] for r in rows])
diffs = {}
for r in rows:
    it = next((i for i in items if i["id"] == r["id"]), None)
    if it is None:
        diffs[r["id"]] = ["<missing>"]; continue
    d = [k for k in r if k != "passphrase" and not (it.get(k) == r[k] and isinstance(it.get(k), bool) == isinstance(r[k], bool))]
    if it.get("passphrase_set") is not False: d.append("passphrase_set")
    if d: diffs[r["id"]] = d
check("every CR maps back to legacy's public_config (numeric equality, all 16 fields, passphrase_set false)", not diffs, json.dumps(diffs))
check("engine is legacy on every source", all(i.get("engine") == "legacy" for i in items))
m = req(R, "GET", "/v1/sources/-/mirror").json()
check("mirror state: informer synced, no errors, no blocked deletes, heartbeat < 12 s", m["informer_synced"] and not m["errors"] and not m["blocked_deletes"] and m["heartbeat_age_s"] < 12, str(m))
# lag of single edits made on L (the follower picks them up from config.json)
reset = lambda: [delete_input(s, L) for s in scratch_ids(L)]
reset()
base = {"id": "si11-lag", "name": "lag 0", "url": "srt://192.0.2.77:9000", "enabled": False}
lags = []
t0 = time.time(); req(L, "POST", "/api/streams", base)
w = wait_for(lambda: req(R, "GET", "/v1/sources/si11-lag").status == 200, 10, 0.02); create_lag = time.time() - t0
check(f"create on legacy visible in the registry cache after {create_lag * 1000:.0f} ms", bool(w))
for i in range(1, EDITS + 1):
    t0 = time.time(); req(L, "POST", "/api/streams", {"id": "si11-lag", "name": f"lag {i}"})
    ok_ = wait_for(lambda: req(R, "GET", "/v1/sources/si11-lag").json().get("name") == f"lag {i}", 10, 0.02)
    lags.append((time.time() - t0) if ok_ else 99)
    time.sleep(0.3)
t0 = time.time(); delete_input("si11-lag", L)
w = wait_for(lambda: req(R, "GET", "/v1/sources/si11-lag").status == 404, 10, 0.02); delete_lag = time.time() - t0
check(f"delete on legacy visible after {delete_lag * 1000:.0f} ms", bool(w))
p50, p95 = pct(lags, 50), pct(lags, 95)
info(f"  mirror lag over {EDITS} edits: p50 {p50 * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms, max {max(lags) * 1000:.0f} ms (poll 0.5 s + watch)")
check(f"mirror lag p95 <= 2 s (p95 {p95:.2f} s)", p95 <= 2.0)
# writes through R: X-SI-Mirror synced, read-your-writes
r = req(R, "POST", "/api/streams", {"id": "si11-lag", "name": "via registry", "url": "srt://192.0.2.77:9000", "enabled": False})
check("write through R: 201 with X-SI-Mirror: synced and the new source is readable at once", r.status == 201 and r.headers.get("x-si-mirror") == "synced" and req(R, "GET", "/v1/sources/si11-lag").status == 200, f"{r.status} {r.headers.get('x-si-mirror')}")
r = req(R, "DELETE", "/api/streams/si11-lag")
check("delete through R: X-SI-Mirror synced and gone from the cache", r.status == 200 and r.headers.get("x-si-mirror") == "synced" and req(R, "GET", "/v1/sources/si11-lag").status == 404, f"{r.status} {r.headers.get('x-si-mirror')}")
reset()
check("no si11 leftovers in legacy", scratch_ids(L) == [])
sys.exit(finish())
