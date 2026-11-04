"""Small in-cluster helper: d_tool.py bstatus | pstats | caughtup | nats_info | kv | metrics <bridge|ingest|api> """
import json
import sys
import time

from lib7 import B, ING, L, P, http_req, jget


def main():
    cmd = sys.argv[1]
    if cmd == "bstatus":
        print(json.dumps(jget(B, "/status")[1]))
    elif cmd == "pstats":
        print(json.dumps(jget(P, "/v1/alarms/stats")[1]))
    elif cmd == "http":
        from urllib.parse import urlparse
        u = urlparse(sys.argv[2])
        s, h, b, t = http_req((u.hostname, u.port or 80), u.path + ("?" + u.query if u.query else ""), sys.argv[3] if len(sys.argv) > 3 else "GET")
        sys.stdout.write(b.decode(errors="replace") + "\n")
        sys.exit(0 if s == 200 else 1)
    elif cmd == "caughtup":
        bt = (sys.argv[2], 80) if len(sys.argv) > 2 else B
        pt = (sys.argv[3], 80) if len(sys.argv) > 3 else P
        b = jget(bt, "/status")[1]
        s = jget(pt, "/v1/alarms/stats")[1]
        ok = b and s and b.get("lag_s", 99) < 2 and s.get("ingest_lag_s") is not None and s["ingest_lag_s"] < 2 and not b.get("last_error")
        print(json.dumps({"bridge": b, "stats": s}))
        sys.exit(0 if ok else 1)
    elif cmd == "gwheader":                     # d_tool.py gwheader <path> present|absent <timeout_s>  -> seconds until X-Served-By: alarm-service is (not) there
        from lib7 import G
        want = sys.argv[3] == "present"
        t0 = time.time()
        while time.time() - t0 < float(sys.argv[4]):
            s, h, b, _ = http_req(G, sys.argv[2], timeout=5)
            if (h.get("x-served-by") == "alarm-service") == want and s == 200:
                print(round(time.time() - t0, 1))
                sys.exit(0)
            time.sleep(0.25)
        sys.exit(1)
    elif cmd == "gwsequence":                   # the Alarms-tab call sequence through the gateway (app.js loadAlarms + detail + editor facets)
        from lib7 import G
        now = time.time()
        s0, u0 = now - 900, now - 1
        paths = [f"/api/alarms/facets?since={s0}", f"/api/alarms/summary?since={s0}&until={u0}", f"/api/alarms/timeline?since={s0}&until={u0}&buckets=120",
                 f"/api/alarms/list?since={s0}&until={u0}&limit=2000", "/api/alarms/list?stream_id=la&minutes=15&limit=50", "/api/alarms/facets"]
        res = []
        for p in paths:
            s, h, b, dt = http_req(G, p, timeout=20)
            try:
                json.loads(b)
                okj = True
            except Exception:
                okj = False
            res.append((p.split("?")[0], s, h.get("x-served-by"), okj, round(dt * 1000)))
        print(json.dumps(res))
        sys.exit(0 if all(r[1] == 200 and r[3] for r in res) else 1)
    elif cmd == "metric":                       # d_tool.py metric <host:port> <name-prefix>  -> sum of matching samples
        h, p = sys.argv[2].split(":")
        txt = http_req((h, int(p)), "/metrics")[2].decode()
        print(sum(float(l.split()[-1]) for l in txt.splitlines() if l.startswith(sys.argv[3]) and not l.startswith("#")))
    elif cmd == "metrics":
        tgt = {"bridge": B, "ingest": (ING, 8080), "api": P}[sys.argv[2]]
        print(http_req(tgt, "/metrics")[2].decode())


main()
