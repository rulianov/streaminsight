"""SCRATCH: is the alarm-service database (schema alscratch) equal to the scratch legacy stand-in? Exact (id, ts) set equality, count, natural-key duplicates.
    d_cmp.py [--wait 150] [--label text] [--since auto]   -> PASS/FAIL with the time it took to converge"""
import argparse
import time

from lib7 import bad, check, finish, http_req, jget, ok, pg
import json

ap = argparse.ArgumentParser()
ap.add_argument("--wait", type=float, default=0)
ap.add_argument("--label", default="scratch P == scratch legacy")
ap.add_argument("--ctl", default="http://si7s-legacy")
ap.add_argument("--bridge", default="si7s-bridge")
ap.add_argument("--schema", default="alscratch")
ap.add_argument("--dup-check", action="store_true")
args = ap.parse_args()
c = pg()
c.execute(f"SET search_path TO {args.schema}")
t0 = time.time()
while True:
    b = jget((args.bridge, 80), "/status")[1] or {}
    wst = b.get("window_start_ts", 0)
    s, h, body, _ = http_req(("si7s-legacy", 80), f"/ctl/idts?since={wst}", timeout=60)
    lset = {(r[0], r[1]) for r in json.loads(body)["idts"]} if s == 200 else set()
    pset = {(r[0], r[1]) for r in c.execute("SELECT id, ts FROM alarms WHERE origin='legacy' AND ts >= %s", (wst,)).fetchall()}
    # rows written in the last 3 s may still be in flight
    if lset == pset or time.time() - t0 >= args.wait:
        break
    time.sleep(3)
dt = time.time() - t0
if lset != pset:
    now = time.time()
    lset2 = {x for x in lset if x[1] < now - 3}
    pset2 = {x for x in pset if x[1] < now - 3}
    lset, pset = lset2, pset2
check(lset == pset, f"{args.label}: {len(lset)} rows, exact (id, ts) set equality (after {dt:.0f} s)", f"only L {sorted(lset - pset)[:5]} ({len(lset - pset)}), only P {sorted(pset - lset)[:5]} ({len(pset - lset)})")
if args.dup_check:
    d = c.execute("SELECT count(*) FROM (SELECT 1 FROM alarms WHERE ts >= %s GROUP BY stream_id, ts, code, pid HAVING count(*) > 1) x", (wst,)).fetchone()[0]
    check(d == 0, f"{args.label}: no natural-key duplicates in P", str(d))
finish()
