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
    elif cmd == "metrics":
        tgt = {"bridge": B, "ingest": (ING, 8080), "api": P}[sys.argv[2]]
        print(http_req(tgt, "/metrics")[2].decode())


main()
