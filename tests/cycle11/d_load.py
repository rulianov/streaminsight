"""d_load.py <seconds> <rps> <name> [targets] : steady GET load from inside the cluster; counts statuses per target and writes /work/<name>.json.
targets (comma list, default reg,src,thumb): reg = R export xlsx, src = R /v1/sources, thumb = G thumbnail of a real input, ths = G thumbnail,
pid = G pidstats, health = R /readyz. Non-2xx and transport errors are failures. Rate is bounded by the argument (the staging node is shared)."""
import json, sys, threading, time, collections
sys.path.insert(0, "/work")
from lib11 import *
secs, rps, name = float(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
targets = (sys.argv[4] if len(sys.argv) > 4 else "reg,src,thumb").split(",")
TH = "/api/streams/hbo/thumbnail"
CALLS = {"reg": (R, "/api/inputs/export?format=xlsx"), "src": (R, "/v1/sources"), "thumb": (G, TH), "pid": (G, "/api/streams/hbo/pidstats?seconds=30"),
         "health": (R, "/readyz"), "ths": (G, TH)}
counts = collections.Counter(); lat = collections.defaultdict(list); errs = []
lock = threading.Lock(); stop = time.time() + secs
def worker(idx):
    gap = len(targets) * 1.0 / rps          # each worker serves one target at rps/len(targets)
    t = targets[idx]; base, path = CALLS[t]; nxt = time.time()
    while time.time() < stop:
        r = req(base, "GET", path, timeout=20)
        with lock:
            counts[(t, r.status or r.error)] += 1; lat[t].append(r.ms)
            if not (200 <= r.status < 300) and len(errs) < 20:
                errs.append((t, r.status, r.error, round(time.time() % 1000, 1)))
        nxt += gap; time.sleep(max(0, nxt - time.time()))
ths = [threading.Thread(target=worker, args=(i,)) for i in range(len(targets))]
[x.start() for x in ths]; [x.join() for x in ths]
total = sum(counts.values()); non2 = sum(v for (t, s), v in counts.items() if not (isinstance(s, int) and 200 <= s < 300))
res = {"total": total, "non2xx": non2, "counts": {f"{t}:{s}": v for (t, s), v in sorted(counts.items(), key=str)},
       "p95_ms": {t: round(pct(v, 95), 1) for t, v in lat.items()}, "errors": errs}
json.dump(res, open(f"/work/{name}.json", "w"))
print(json.dumps(res))
