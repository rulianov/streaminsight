"""SCRATCH: is the scte35-service database (schema scscratch, legacy-origin rows) equal to the scratch legacy stand-in? Exact (id, ts) set equality, count, sha256(data) per id, natural-key duplicates.
    d_cmp.py [--wait 150] [--label text] [--dup-check]   -> PASS/FAIL with the time it took to converge"""
import argparse
import hashlib
import json
import time

from lib8 import check, finish, http_req, jget, pg

ap = argparse.ArgumentParser()
ap.add_argument("--wait", type=float, default=0)
ap.add_argument("--label", default="scratch P == scratch legacy")
ap.add_argument("--bridge", default="si8s-bridge")
ap.add_argument("--schema", default="scscratch")
ap.add_argument("--dup-check", action="store_true")
args = ap.parse_args()
c = pg(args.schema)
t0 = time.time()
while True:
    b = jget((args.bridge, 80), "/status")[1] or {}
    wst = b.get("window_start_ts", 0)
    s, h, body, _ = http_req(("si8s-legacy", 80), f"/api/scte35?since={wst}&limit=10000", timeout=60)
    lrows = json.loads(body) if s == 200 else []
    lset = {(r["id"], r["ts"]) for r in lrows}
    ldig = {r["id"]: hashlib.sha256(json.dumps(r["data"]).encode()).hexdigest() for r in lrows}
    prows = c.execute("SELECT id, ts, data FROM scte35 WHERE origin='legacy' AND ts >= %s", (wst,)).fetchall()
    pset = {(r[0], r[1]) for r in prows}
    pdig = {r[0]: hashlib.sha256(r[2].encode()).hexdigest() for r in prows}
    if lset == pset and ldig == pdig or time.time() - t0 >= args.wait:
        break
    time.sleep(3)
dt = time.time() - t0
if lset != pset:                          # rows written in the last 3 s may still be in flight
    now = time.time()
    lset = {x for x in lset if x[1] < now - 3}
    pset = {x for x in pset if x[1] < now - 3}
check(lset == pset, f"{args.label}: {len(lset)} rows, exact (id, ts) set equality (after {dt:.0f} s)", f"only L {sorted(lset - pset)[:5]} ({len(lset - pset)}), only P {sorted(pset - lset)[:5]} ({len(pset - lset)})")
common = {i for i, _ in lset & pset}
check(all(ldig[i] == pdig[i] for i in common), f"{args.label}: sha256(data) equal for all {len(common)} rows")
if args.dup_check:
    d = c.execute("SELECT count(*) FROM (SELECT 1 FROM scte35 WHERE origin='legacy' AND ts >= %s GROUP BY stream_id, ts, data HAVING count(*) > 1) x", (wst,)).fetchone()[0]
    check(d == 0, f"{args.label}: no natural-key duplicates in P", str(d))
finish()
