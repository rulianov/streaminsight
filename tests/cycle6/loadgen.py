"""In-cluster bounded load generator (runs in the tools pod: python 3.12 of the service image; stdlib only).
usage: kubectl exec -i ta6-tools -- python - '<json spec>' < loadgen.py   -> one JSON result line
spec: {"base": "http://host", "paths": ["/api/analysis/1000001", "/api/analyses?limit=200"], "threads": 8, "duration": 150, "rps": 120, "timeout": 30,
       "stop_file": "/tmp/stop-x"}   (stop_file: the run ends early, after its in-flight requests, as soon as that file exists)
Every request opens a new connection (like a gateway spreading over pods). rps is the TOTAL cap (the load stays bounded); duration in seconds."""
import http.client
import json
import os
import sys
import threading
import time
import urllib.parse

spec = json.loads(sys.argv[1])
u = urllib.parse.urlparse(spec["base"])
paths, n_threads, end = spec["paths"], spec.get("threads", 8), time.time() + spec["duration"]
gap = n_threads / float(spec.get("rps", 100))
codes, lat, lock = {}, [], threading.Lock()


def worker(k):
    i, nxt = k, time.time()
    while time.time() < end and not (spec.get("stop_file") and os.path.exists(spec["stop_file"])):
        nxt += gap
        t = time.perf_counter()
        try:
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=spec.get("timeout", 30))
            c.request("GET", paths[i % len(paths)])
            r = c.getresponse()
            r.read()
            code = str(r.status)
            c.close()
        except Exception as exc:
            code = "ERR"
        with lock:
            codes[code] = codes.get(code, 0) + 1
            lat.append((time.perf_counter() - t) * 1000)
        i += 1
        time.sleep(max(0.0, nxt - time.time()))


ts = [threading.Thread(target=worker, args=(k,)) for k in range(n_threads)]
[t.start() for t in ts]
[t.join() for t in ts]
lat.sort()
print(json.dumps({"requests": sum(codes.values()), "codes": codes, "errors": sum(v for k, v in codes.items() if k != "200"),
                  "p50_ms": round(lat[len(lat) // 2], 1) if lat else None, "p95_ms": round(lat[int(len(lat) * .95) - 1], 1) if lat else None,
                  "seconds": round(time.time() - (end - spec["duration"]), 1), "max_ms": round(lat[-1], 1) if lat else None}))
