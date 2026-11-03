"""In-cluster frame-stepping load generator (runs in the tools pod: python 3.12 of the service image; stdlib only).
Usage: kubectl exec -i mi4-tools -- python - '<json spec>' < loadgen.py   -> prints one JSON result line.
spec: {"base": "http://host", "files": [{"path": "...", "stream": 0}], "fmt": "png", "ns": [0..239], "mode": "seq"|"shuffle",
       "passes": 1, "clients": 1, "deint": "off", "parity": "auto", "fresh_conn": true, "seed": 1, "timeout": 120}
seq: one thread per file steps ns in order (parallel files). shuffle: `clients` threads share the shuffled work list
(passes x files x ns). Every request opens a NEW connection (like a gateway balancing across pods) unless fresh_conn=false."""
import http.client, json, random, statistics, sys, threading, time, urllib.parse

spec = json.loads(sys.argv[1])
u = urllib.parse.urlparse(spec["base"])
TIMEOUT = spec.get("timeout", 120)


def conn():
    return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=TIMEOUT)


def get(path, c=None):
    c = c or conn()
    t = time.perf_counter()
    c.request("GET", path)
    r = c.getresponse()
    body = r.read()
    dt = (time.perf_counter() - t) * 1000
    h = {k.lower(): v for k, v in r.getheaders()}
    if c is not None and not spec.get("fresh_conn", True):
        pass
    else:
        c.close()
    return r.status, h, body, dt


files = []
for f in spec["files"]:
    q = urllib.parse.urlencode({"path": f["path"], "stream": f.get("stream", 0)})
    st, _, body, _ = get("/api/media/index?" + q)
    if st != 200:
        print(json.dumps({"error": "index %s: %s %s" % (f["path"], st, body[:200].decode(errors="replace"))}))
        sys.exit(2)
    idx = json.loads(body)
    files.append({**f, "version": idx.get("version", 4), "count": idx.get("count")})

results = []
lock = threading.Lock()


def one(f, n):
    q = urllib.parse.urlencode({"path": f["path"], "stream": f.get("stream", 0), "n": n, "fmt": spec.get("fmt", "png"),
                                "index": f["version"], "deint": spec.get("deint", "off"), "parity": spec.get("parity", "auto")})
    try:
        st, h, body, dt = get("/api/media/frame?" + q)
        info = json.loads(h.get("x-frame-info", "{}") or "{}")
        rec = (st, dt, bool(info.get("cached")), h.get("x-si-pod", ""), len(body), n, f["path"])
    except Exception as exc:
        rec = (0, 0.0, False, "ERR " + str(exc)[:60], 0, n, f["path"])
    with lock:
        results.append(rec)


ns = spec["ns"]
t0 = time.time()
threads = []
if spec.get("mode", "seq") == "seq":
    def run(f):
        for n in ns:
            one(f, n)
    threads = [threading.Thread(target=run, args=(f,)) for f in files]
else:
    work = [(f, n) for _ in range(spec.get("passes", 1)) for f in files for n in ns]
    random.Random(spec.get("seed", 1)).shuffle(work)
    it = iter(work)

    def run(_f=None):
        while True:
            with lock:
                item = next(it, None)
            if item is None:
                return
            one(*item)
    threads = [threading.Thread(target=run) for _ in range(spec.get("clients", 1))]
for t in threads:
    t.start()
for t in threads:
    t.join()
wall = time.time() - t0


def pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    return round(vals[min(len(vals) - 1, int(round(p / 100 * (len(vals) - 1))))], 1)


ok = [r for r in results if r[0] == 200]
lat = [r[1] for r in ok]
pods = {}
for r in ok:
    pods[r[3]] = pods.get(r[3], 0) + 1
cold = [r[1] for r in ok if not r[2]]
warm = [r[1] for r in ok if r[2]]
out = {"requests": len(results), "ok": len(ok), "errors": len(results) - len(ok),
       "error_samples": sorted({str(r[0]) + " " + r[3] for r in results if r[0] != 200})[:5],
       "hits": sum(1 for r in ok if r[2]), "hit_rate": round(sum(1 for r in ok if r[2]) / max(1, len(ok)), 4),
       "p50": pct(lat, 50), "p95": pct(lat, 95), "p99": pct(lat, 99), "mean": round(statistics.mean(lat), 1) if lat else None,
       "hit_p50": pct(warm, 50), "hit_p95": pct(warm, 95), "miss_p50": pct(cold, 50), "miss_p95": pct(cold, 95),
       "pods": pods, "wall_s": round(wall, 1), "bytes_avg": int(statistics.mean([r[4] for r in ok])) if ok else 0}
print(json.dumps(out))
