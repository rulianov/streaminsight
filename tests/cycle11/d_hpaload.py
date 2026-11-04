"""d_hpaload.py <seconds> <target> <threads> <total rps> <name> : bounded GET load to make an HPA scale. target: reg (R xlsx export, CPU heavy: served from the cache)
or gw (G thumbnail of an UNKNOWN id: the gateway proxies a tiny JSON request to legacy-core). Writes /work/<name>.json (statuses)."""
import json, sys, threading, time, collections
sys.path.insert(0, "/work")
from lib11 import *
secs, target, threads, rps, name = float(sys.argv[1]), sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5]
base, path = (R, "/api/inputs/export?format=xlsx") if target == "reg" else (G, "/api/streams/si11-nope/thumbnail")
cnt = collections.Counter(); lat = []; lock = threading.Lock(); stop = time.time() + secs
def worker():
    gap = threads / rps; nxt = time.time()
    while time.time() < stop:
        r = req(base, "GET", path, timeout=30)
        with lock:
            cnt[r.status or r.error] += 1; lat.append(r.ms)
        nxt += gap; time.sleep(max(0, nxt - time.time()))
ts = [threading.Thread(target=worker) for _ in range(threads)]
[t.start() for t in ts]; [t.join() for t in ts]
res = {"counts": {str(k): v for k, v in cnt.items()}, "total": sum(cnt.values()), "p95_ms": round(pct(lat, 95), 1), "non2xx": sum(v for k, v in cnt.items() if not (isinstance(k, int) and 200 <= k < 300))}
json.dump(res, open(f"/work/{name}.json", "w")); print(json.dumps(res))
