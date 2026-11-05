"""Bounded load and timing, in-cluster (GET only).
  d_load.py tabs <n> <seconds> [--p host]   n simulated SCTE-35 tabs: each polls /api/scte35?limit=2000 every 5 s (and facets every 30 s) with a random phase; hard cap 900 s; prints error counts and latency
  d_load.py timing <n>                      n alternating requests to L (legacy-core) and P for Q2 (limit=2000), facets and a 1-hour closed window; p50/p95/max and the P/L ratio
  d_load.py health <n> <label>              n GET /api/health on legacy-core (sequential); p50/p95/max
  d_load.py rps <rps> <seconds> <path>      constant-rate loop against P (rolling-update / rollback checks): counts non-2xx, connection errors, max latency"""
import sys
import threading
import time
import random

from lib8 import L, P, check, finish, http_req, pct

cmd = sys.argv[1]
if "--p" in sys.argv:
    P = (sys.argv[sys.argv.index("--p") + 1], 80)
if cmd == "tabs":
    n, secs = int(sys.argv[2]), min(float(sys.argv[3]), 900)
    stop = time.time() + secs
    res = {"list": [], "facets": [], "err": 0, "n": 0}
    lock = threading.Lock()

    def tab(i):
        time.sleep(random.random() * 5)
        last_f = 0
        while time.time() < stop:
            t0 = time.time()
            if t0 - last_f >= 30:
                s, h, b, dt = http_req(P, "/api/scte35/facets", timeout=30)
                last_f = t0
                with lock:
                    res["facets"].append(dt)
                    res["n"] += 1
                    res["err"] += s != 200
            s, h, b, dt = http_req(P, "/api/scte35?limit=2000", timeout=30)
            with lock:
                res["list"].append(dt)
                res["n"] += 1
                res["err"] += s != 200
            time.sleep(max(0, 5 - (time.time() - t0)))
    ts = [threading.Thread(target=tab, args=(i,), daemon=True) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    print(f"info: {n} tabs, {secs:.0f} s: {res['n']} requests, {res['err']} errors; list p50={pct(res['list'], .5) * 1000:.0f} ms p95={pct(res['list'], .95) * 1000:.0f} ms max={max(res['list']) * 1000:.0f} ms; "
          f"facets p95={pct(res['facets'], .95) * 1000:.0f} ms")
    check(res["err"] == 0, f"{n} tabs for {secs:.0f} s: 0 non-200 answers ({res['n']} requests)", str(res["err"]))
elif cmd == "timing" and "--r" in sys.argv:        # timing --r <ref-host> <n> : P against the reference R holding the SAME rows (R loaded by d_parity.py real): same payload, same data
    ref = (sys.argv[sys.argv.index("--r") + 1], 80)
    ref = (ref[0] if "." in ref[0] else ref[0] + ".streaminsight-staging.svc.cluster.local", 80)
    n = int(sys.argv[-1])
    now = time.time()
    for name, path in {"Q2 list limit=2000": "/api/scte35?limit=2000", "facets": "/api/scte35/facets", "1h closed window": f"/api/scte35?since={now - 3600}&until={now - 30}&limit=2000"}.items():
        tr, tp = [], []
        for _ in range(n):
            tr.append(http_req(ref, path)[3])
            tp.append(http_req(P, path)[3])
        _, _, br, _ = http_req(ref, path)
        _, _, bp, _ = http_req(P, path)
        print(f"info: {name}: R p50={pct(tr, .5) * 1000:.1f} p95={pct(tr, .95) * 1000:.1f} ms | P p50={pct(tp, .5) * 1000:.1f} p95={pct(tp, .95) * 1000:.1f} ms | P/R p95 = {pct(tp, .95) / pct(tr, .95):.2f}; payload R={len(br)} B P={len(bp)} B")
elif cmd == "rounds":        # rounds <rounds> <n> <window_start_ts> : P vs L (and P vs R if --r) over several rounds; Q2 on the SAME window since=wst+1 until=fixed (identical bodies required), Q2 unfiltered, facets
    rounds, n, wst = int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
    ref = None
    if "--r" in sys.argv:
        h = sys.argv[sys.argv.index("--r") + 1]
        ref = (h if "." in h else h + ".streaminsight-staging.svc.cluster.local", 80)
    until = time.time() - 60
    paths = {"Q2 same window (since=window_start, until fixed)": f"/api/scte35?since={wst + 1}&until={until}&limit=2000", "Q2 limit=2000 (unfiltered)": "/api/scte35?limit=2000", "facets": "/api/scte35/facets"}
    for name, path in paths.items():
        tl_all, tp_all, tr_all, ratios, rr = [], [], [], [], []
        for _r in range(rounds):
            tl, tp, tr = [], [], []
            for _ in range(n):
                tl.append(http_req(L, path)[3]); tp.append(http_req(P, path)[3])
                if ref:
                    tr.append(http_req(ref, path)[3])
            ratios.append(pct(tp, .95) / pct(tl, .95)); tl_all += tl; tp_all += tp
            if ref:
                rr.append(pct(tp, .95) / pct(tr, .95)); tr_all += tr
            print(f"info:   round {_r + 1}: L p95={pct(tl, .95) * 1000:.1f} ms P p95={pct(tp, .95) * 1000:.1f} ms P/L={ratios[-1]:.2f}" + (f" R p95={pct(tr, .95) * 1000:.1f} ms P/R={rr[-1]:.2f}" if ref else ""))
        s_l, _, bl, _ = http_req(L, path)
        s_p, _, bp, _ = http_req(P, path)
        same = (s_l, bl) == (s_p, bp)
        pooled = pct(tp_all, .95) / pct(tl_all, .95)
        print(f"info: {name}: pooled L p50={pct(tl_all, .5) * 1000:.1f} p95={pct(tl_all, .95) * 1000:.1f} ms | P p50={pct(tp_all, .5) * 1000:.1f} p95={pct(tp_all, .95) * 1000:.1f} ms | pooled P/L p95={pooled:.2f}, per round {[round(x, 2) for x in ratios]}"
              + (f" | pooled P/R p95={pct(tp_all, .95) / pct(tr_all, .95):.2f}" if ref else "") + f"; payload L={len(bl)} B P={len(bp)} B; bodies identical={same}")
        check(pooled <= 1.2, f"{name}: P p95 <= 1.2 x L p95 (pooled ratio {pooled:.2f}, {rounds} rounds x {n}; bodies identical={same})")
elif cmd == "timing":
    n = int(sys.argv[2])
    now = time.time()
    paths = {"Q2 list limit=2000": "/api/scte35?limit=2000", "facets": "/api/scte35/facets", "1h closed window": f"/api/scte35?since={now - 3600}&until={now - 30}&limit=2000"}
    for name, path in paths.items():
        tl, tp = [], []
        for _ in range(n):
            tl.append(http_req(L, path)[3])
            tp.append(http_req(P, path)[3])
        rl, rp = pct(tl, .95), pct(tp, .95)
        print(f"info: {name}: L p50={pct(tl, .5) * 1000:.1f} p95={rl * 1000:.1f} ms | P p50={pct(tp, .5) * 1000:.1f} p95={rp * 1000:.1f} ms | P/L p95 = {rp / rl:.2f}")
        s_l, _, bl, _ = http_req(L, path)
        s_p, _, bp, _ = http_req(P, path)
        print(f"info:   payload L={len(bl)} B P={len(bp)} B (L holds more history: its answer is larger)")
        if name != "1h closed window":
            check(rp <= 1.2 * rl, f"{name}: P p95 {rp * 1000:.1f} ms <= 1.2 x L p95 {rl * 1000:.1f} ms (ratio {rp / rl:.2f})")
elif cmd == "health":
    n = int(sys.argv[2])
    v = []
    for _ in range(n):
        s, h, b, dt = http_req(L, "/api/health")
        v.append(dt)
        time.sleep(0.05)
    print(f"info: legacy /api/health [{sys.argv[3]}] n={n} p50={pct(v, .5) * 1000:.2f} ms p95={pct(v, .95) * 1000:.2f} ms max={max(v) * 1000:.2f} ms")
    print(f"RESULT {sys.argv[3]} {pct(v, .95) * 1000:.3f}")
elif cmd == "rps":
    rps, secs, path = float(sys.argv[2]), min(float(sys.argv[3]), 600), sys.argv[4]
    bad_n = err = n = 0
    mx = 0.0
    stop = time.time() + secs
    nxt = time.time()
    lock = threading.Lock()

    def one():
        global bad_n, err, n, mx
        s, h, b, dt = http_req(P, path, timeout=10)
        with lock:
            n += 1
            mx = max(mx, dt)
            if s == 0:
                err += 1
            elif not 200 <= s < 300:
                bad_n += 1
    ths = []
    while time.time() < stop:
        t = threading.Thread(target=one, daemon=True)
        t.start()
        ths.append(t)
        nxt += 1 / rps
        time.sleep(max(0, nxt - time.time()))
    [t.join(15) for t in ths]
    maxfail = int(sys.argv[sys.argv.index("--max-fail") + 1]) if "--max-fail" in sys.argv else 0
    print(f"info: {n} requests at {rps}/s for {secs:.0f} s: {bad_n} non-2xx, {err} connection errors, max latency {mx * 1000:.0f} ms")
    check(bad_n + err <= maxfail, f"{path[:40]}: {bad_n + err} failed of {n} (allowed {maxfail})")
finish()
