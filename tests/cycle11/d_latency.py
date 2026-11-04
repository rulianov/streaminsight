"""G4 latency: thumbnails through G vs directly through L, interleaved (same conditions), rotating over the real inputs. d_latency.py <seconds> <rps each>."""
import sys, threading, time, collections
sys.path.insert(0, "/work")
from lib11 import *
secs, rps = float(sys.argv[1]), float(sys.argv[2])
ids = [r["id"] for r in streams_via(L)]
lat = {"L": [], "G": []}; st = collections.Counter(); lock = threading.Lock(); stop = time.time() + secs
def worker(name, base, off):
    i = off; nxt = time.time()
    while time.time() < stop:
        r = req(base, "GET", f"/api/streams/{ids[i % len(ids)]}/thumbnail", timeout=15); i += 1
        with lock:
            lat[name].append(r.ms); st[(name, r.status)] += 1
        nxt += 1.0 / (rps / 2)          # two workers per side
        time.sleep(max(0, nxt - time.time()))
ths = [threading.Thread(target=worker, args=(n, b, o)) for n, b in (("L", L), ("G", G)) for o in (0, 5)]
[t.start() for t in ths]; [t.join() for t in ths]
for n in ("L", "G"):
    info(f"  {n}: {len(lat[n])} req, p50 {pct(lat[n], 50):.1f} ms, p95 {pct(lat[n], 95):.1f} ms, p99 {pct(lat[n], 99):.1f} ms")
info(f"  statuses {dict(st)}")
added = pct(lat["G"], 95) - pct(lat["L"], 95)
check(f"thumbnail latency through G: added p95 {added:.1f} ms <= 15 ms at {rps:g} rps per side", added <= 15)
bad_ = sum(v for (n, s), v in st.items() if s not in (200, 202))
check("no non-200/202 answers during the latency run", bad_ == 0, str(dict(st)))
sys.exit(finish())
