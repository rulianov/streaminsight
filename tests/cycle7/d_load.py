"""Bounded request-loop / load generator, in the cluster. Prints a per-second error timeline and latency percentiles.
    d_load.py --target P|G|<host> --seconds N --rps R|--threads T [--path-set ui|summary24h|list10k|facets] [--timeline]
A request counts as failed when it is not 2xx (including connection errors). The set `ui` cycles through the UI's four requests + facets."""
import argparse
import threading
import time

from lib7 import G, P, finish, http_req, pct, check, ok, bad

ap = argparse.ArgumentParser()
ap.add_argument("--target", default="P")
ap.add_argument("--seconds", type=float, default=60)
ap.add_argument("--rps", type=float, default=0)
ap.add_argument("--threads", type=int, default=0)
ap.add_argument("--path-set", default="ui")
ap.add_argument("--expect-served-by", default="")
ap.add_argument("--max-fail", type=int, default=0)
ap.add_argument("--label", default="load")
args = ap.parse_args()
tgt = {"P": P, "G": G}.get(args.target) or (args.target, 80)
import socket
tgt = (socket.gethostbyname(tgt[0]), tgt[1])      # resolve ONCE: a lookup per request (search-domain expansion) overloads CoreDNS at hundreds of rps and fails in bursts
now = time.time()
U = "until=%f"
SETS = {
    "ui": ["/api/alarms/facets?since={s}", "/api/alarms/summary?since={s}&until={u}", "/api/alarms/timeline?since={s}&until={u}&buckets=120",
           "/api/alarms/list?since={s}&until={u}&limit=2000", "/api/alarms/facets"],
    "summary24h": ["/api/alarms/summary?since={s24}&until={u}"],
    "list10k": ["/api/alarms/list?since={s24}&until={u}&limit=10000"],
    "facets": ["/api/alarms/facets"],
}
res, lock = [], threading.Lock()
end = now + args.seconds


def paths():
    t = time.time()
    return [p.format(s=t - 900, u=t - 1, s24=t - 86400) for p in SETS[args.path_set]]


def worker(idx, n, per_thread_interval):
    i = idx
    nxt = time.time()
    while time.time() < end:
        ps = paths()
        p = ps[i % len(ps)]
        i += n or 1
        t0 = time.time()
        s, h, b, dt = http_req(tgt, p, timeout=20)
        with lock:
            res.append((t0, s, dt, h.get("x-served-by", ""), b[:60] if s == 0 else b""))
        if per_thread_interval:
            nxt += per_thread_interval
            time.sleep(max(0.0, nxt - time.time()))


ths = []
if args.rps:
    n = max(1, int(args.rps / 5) + 1)                  # a few threads, each paced
    for k in range(n):
        ths.append(threading.Thread(target=worker, args=(k, n, n / args.rps)))
else:
    for k in range(args.threads or 4):
        ths.append(threading.Thread(target=worker, args=(k, args.threads or 4, 0)))
for t in ths:
    t.start()
for t in ths:
    t.join()
bad_n = [r for r in res if not (200 <= r[1] < 300)]
lat = [r[2] for r in res if 200 <= r[1] < 300]
byc = {}
for r in res:
    byc[r[1]] = byc.get(r[1], 0) + 1
dur = max(r[0] for r in res) - min(r[0] for r in res) if res else 0
print(f"info: [{args.label}] {len(res)} requests in {dur:.0f} s ({len(res) / max(dur, 1):.1f} rps), status counts {byc}, latency p50 {pct(lat, .5) * 1000:.0f} p95 {pct(lat, .95) * 1000:.0f} p99 {pct(lat, .99) * 1000:.0f} max {max(lat or [0]) * 1000:.0f} ms")
if bad_n:
    tl = {}
    for r in bad_n:
        tl[int(r[0] - now)] = tl.get(int(r[0] - now), 0) + 1
    print(f"info: [{args.label}] non-2xx per second offset: {dict(sorted(tl.items())[:30])}")
if bad_n:
    kinds = {}
    for r in bad_n:
        k = (r[1], r[4].decode(errors="replace")[:50])
        kinds[k] = kinds.get(k, 0) + 1
    print(f"info: [{args.label}] failure kinds (status, error): {sorted(kinds.items(), key=lambda kv: -kv[1])[:5]}")
sb = {r[3] for r in res}
print(f"info: [{args.label}] X-Served-By values: {sorted(sb)}")
check(len(bad_n) <= args.max_fail, f"[{args.label}] {len(bad_n)} non-2xx of {len(res)} (allowed {args.max_fail})")
if args.expect_served_by:
    check(sb == {args.expect_served_by}, f"[{args.label}] every response X-Served-By: {args.expect_served_by}", str(sb))
finish()
