"""Live latency (design 8.5): poll P /api/alarms/list?minutes=1&limit=50 every 250 ms for --seconds; each new (id, ts) must be visible
first_seen - ts < 3 s (100%). Also the server-side received_at - ts over the rows seen (PostgreSQL), p99 < 1 s, max < 3 s.
    d_latency.py [--seconds 1800] [--target P-host] [--via-gateway] [--max-s 3]"""
import argparse
import json
import time

from lib7 import G, P, bad, check, finish, http_req, ok, pct, pg

ap = argparse.ArgumentParser()
ap.add_argument("--seconds", type=float, default=1800)
ap.add_argument("--target", default="")
ap.add_argument("--via-gateway", action="store_true")
ap.add_argument("--max-s", type=float, default=3.0)
ap.add_argument("--schema", default="public")
args = ap.parse_args()
tgt = G if args.via_gateway else ((args.target, 80) if args.target else P)
seen, lat, errors, polls, served = {}, [], 0, 0, set()
first = True
end = time.time() + args.seconds
while time.time() < end:
    t0 = time.time()
    s, h, b, _ = http_req(tgt, "/api/alarms/list?minutes=1&limit=50", timeout=5)
    now = time.time()
    polls += 1
    served.add(h.get("x-served-by"))
    if s != 200:
        errors += 1
    else:
        for r in json.loads(b):
            k = (r["id"], r["ts"])
            if k not in seen:
                seen[k] = now
                if not first:
                    lat.append(now - r["ts"])
    first = False
    time.sleep(max(0.0, 0.25 - (time.time() - t0)))
print(f"info: {polls} polls, {len(lat)} new alarms seen, {errors} non-200; X-Served-By {sorted(map(str, served))}")
if args.via_gateway:
    check("alarm-service" in served, "gateway answers carry X-Served-By: alarm-service", str(served))
check(errors == 0, "no failed polls", str(errors))
if lat:
    print(f"info: first_seen - ts: p50 {pct(lat, .5):.2f} s  p95 {pct(lat, .95):.2f} s  p99 {pct(lat, .99):.2f} s  max {max(lat):.2f} s")
    check(max(lat) < args.max_s, f"100% of {len(lat)} alarms visible in under {args.max_s:.0f} s (max {max(lat):.2f} s)")
else:
    bad("no new alarm appeared during the run: latency not measured (alarm rate too low?)")
if not args.via_gateway:
    c = pg()
    c.execute(f"SET search_path TO {args.schema}")
    ids = [k[0] for k in seen]
    rows = c.execute("SELECT id, extract(epoch from received_at) - ts FROM alarms WHERE id = ANY(%s)", (ids,)).fetchall()
    d = [r[1] for r in rows]
    if d:
        print(f"info: server side received_at - ts over {len(d)} rows: p50 {pct(d, .5):.2f} p99 {pct(d, .99):.2f} max {max(d):.2f} s")
        check(pct(d, .99) < 1.0 and max(d) < 3.0, "server-side p99 < 1 s and max < 3 s")
finish()
