"""HTTP load / probe loop (run in si9-drv).
    d_load.py rps <host:port> <path> <rate> <seconds>     fixed request rate; prints per-status counts, errors, p50/p95/max seconds
    d_load.py burst <host:port> <path> <concurrency> <seconds>   as many requests as possible with N workers (HPA test)
Exit 0 only when every request returned 2xx (rps mode)."""
import sys
import threading
import time
from collections import Counter

from lib9 import http_req, pct, target


def main():
    mode, tgt, path = sys.argv[1], target(sys.argv[2]), sys.argv[3]
    lat, codes, lock = [], Counter(), threading.Lock()

    def one():
        s, h, b, t = http_req(tgt, path, timeout=30)
        with lock:
            codes[s] += 1
            lat.append(t)
    end = time.time() + float(sys.argv[5])
    if mode == "rps":
        rate = float(sys.argv[4])
        threads, t0, i = [], time.time(), 0
        while time.time() < end:
            due = t0 + i / rate
            time.sleep(max(0.0, due - time.time()))
            th = threading.Thread(target=one)
            th.start()
            threads.append(th)
            i += 1
        for th in threads:
            th.join()
    else:
        def worker():
            while time.time() < end:
                one()
        ths = [threading.Thread(target=worker) for _ in range(int(sys.argv[4]))]
        [t.start() for t in ths]
        [t.join() for t in ths]
    total = sum(codes.values())
    print({"requests": total, "codes": dict(codes), "p50": round(pct(lat, .5), 3), "p95": round(pct(lat, .95), 3), "max": round(max(lat or [0]), 3)})
    sys.exit(0 if mode != "rps" or all(200 <= c < 300 for c in codes) else 1)


main()
