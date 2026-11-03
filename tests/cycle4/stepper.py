"""In-cluster request driver for the restart / drain / HPA tests (service image python 3.12, stdlib only).
spec modes:
  loop : {"mode":"loop","base":..., "files":[{"path","stream"}], "duration":40, "rps":5, "fmt":"png", "ns":[...], "deint":"off", "version":4,
          "parallel":false}  one request every 1/rps s (own thread, new connection), cycling files and shuffled ns; prints per-status counts,
          error timeline (offset seconds, status or exception) and latency p50/p95/max.
  burst: {"mode":"burst","base":..., "urls":[ "/path?..", ...]}  all at once; prints status and seconds per request.
  cold : {"mode":"cold","base":..., "files":[...], "clients":4, "duration":120, "deint":"bwdif"}  `clients` threads step sequentially through
          every frame of their file (HPA load); prints requests and errors."""
import http.client, json, random, sys, threading, time, urllib.parse

spec = json.loads(sys.argv[1])
u = urllib.parse.urlparse(spec["base"])


def get(path, timeout=300):
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    t = time.perf_counter()
    try:
        c.request("GET", path, headers=spec.get("headers", {}))
        r = c.getresponse()
        body = r.read()
        return r.status, time.perf_counter() - t, {k.lower(): v for k, v in r.getheaders()}, body
    finally:
        c.close()


def version(f):
    q = urllib.parse.urlencode({"path": f["path"], "stream": f.get("stream", 0)})
    return json.loads(get("/api/media/index?" + q)[3])


def frame_url(f, n, v, deint="off", fmt="png"):
    return "/api/media/frame?" + urllib.parse.urlencode({"path": f["path"], "stream": f.get("stream", 0), "n": n, "fmt": fmt,
                                                         "index": v["version"], "deint": deint, "parity": "auto"})


def pct(vals, p):
    vals = sorted(vals)
    return round(vals[min(len(vals) - 1, int(round(p / 100 * (len(vals) - 1))))] * 1000, 1) if vals else None


mode = spec["mode"]
if mode == "burst":
    res = []
    lock = threading.Lock()

    def one(url):
        t = time.time()
        try:
            st, dt, h, _ = get(url)
            r = (st, round(dt, 2), h.get("x-si-pod", ""))
        except Exception as exc:
            r = ("ERR", round(time.time() - t, 2), str(exc)[:80])
        with lock:
            res.append(r)
    ths = [threading.Thread(target=one, args=(x,)) for x in spec["urls"]]
    [t.start() for t in ths]
    [t.join() for t in ths]
    print(json.dumps({"results": res, "ok": sum(1 for r in res if r[0] == 200), "n": len(res), "max_s": max(r[1] for r in res)}))
elif mode == "loop":
    files = spec["files"]
    vers = [version(f) for f in files]
    rnd = random.Random(1)
    t0 = time.time()
    events, lat = [], []
    lock = threading.Lock()
    threads = []

    def one(i, off):
        f, v = files[i % len(files)], vers[i % len(files)]
        n = rnd.randrange(v["count"] if spec.get("full") else min(v["count"], 240))
        try:
            st, dt, _, _ = get(frame_url(f, n, v, spec.get("deint", "off"), spec.get("fmt", "png")), 60)
            with lock:
                events.append((round(off, 2), st))
                lat.append(dt)
        except Exception as exc:
            with lock:
                events.append((round(off, 2), "ERR " + str(exc)[:60]))
    i = 0
    gap = 1.0 / spec["rps"]
    while time.time() - t0 < spec["duration"]:
        th = threading.Thread(target=one, args=(i, time.time() - t0))
        th.start()
        threads.append(th)
        i += 1
        nxt = t0 + i * gap
        time.sleep(max(0, nxt - time.time()))
    [t.join() for t in threads]
    counts = {}
    for _, st in events:
        counts[str(st)] = counts.get(str(st), 0) + 1
    print(json.dumps({"requests": len(events), "counts": counts, "errors": [e for e in events if e[1] != 200][:30],
                      "p50": pct(lat, 50), "p95": pct(lat, 95), "max": pct(lat, 100)}))
elif mode == "cold":
    stop = time.time() + spec["duration"]
    stats = {"requests": 0, "errors": 0}
    lock = threading.Lock()

    def run(f):
        v = version(f)
        n = 0
        while time.time() < stop:
            try:
                st = get(frame_url(f, n % v["count"], v, spec.get("deint", "bwdif")), 120)[0]
            except Exception:
                st = 0
            with lock:
                stats["requests"] += 1
                stats["errors"] += st != 200
            n += 1
    ths = [threading.Thread(target=run, args=(spec["files"][i % len(spec["files"])],)) for i in range(spec["clients"])]
    [t.start() for t in ths]
    [t.join() for t in ths]
    print(json.dumps(stats))
