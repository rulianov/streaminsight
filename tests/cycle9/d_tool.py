"""Small in-cluster helper: d_tool.py bstatus | pstats | caughtup [writer-host:port] | http <url> [method] | metric <host:port> <prefix> | sql <schema> <query> | wmetrics <host:port>"""
import json
import sys

from lib9 import B, P, http_req, jget, pg, prom


def main():
    cmd = sys.argv[1]
    if cmd == "bstatus":
        print(json.dumps(jget(B, "/status")[1]))
    elif cmd == "pstats":
        print(json.dumps(jget(P, "/v1/metrics/stats")[1]))
    elif cmd == "http":
        from urllib.parse import urlparse
        u = urlparse(sys.argv[2])
        s, h, b, t = http_req((u.hostname, u.port or 80), u.path + ("?" + u.query if u.query else ""), sys.argv[3] if len(sys.argv) > 3 else "GET")
        sys.stdout.write(b.decode(errors="replace") + "\n")
        sys.exit(0 if s == 200 else 1)
    elif cmd == "caughtup":
        b = jget(B, "/status")[1]
        s = jget(P, "/v1/metrics/stats")[1]
        lag = (s or {}).get("ingest", {})
        ok = bool(b) and bool(s) and (b.get("lag_s") or 99) < 3 and not b.get("last_error") and lag.get("lag_s") is not None and lag["lag_s"] < 3 and lag.get("status") == "ok"
        print(json.dumps({"bridge": b, "stats": s}))
        sys.exit(0 if ok else 1)
    elif cmd == "metric":
        h, p = sys.argv[2].split(":")
        txt = http_req((h, int(p)), "/metrics")[2].decode()
        print(prom(txt, sys.argv[3]))
    elif cmd == "wmetrics":
        h, p = sys.argv[2].split(":")
        print(http_req((h, int(p)), "/metrics")[2].decode())
    elif cmd == "sql":
        c = pg(sys.argv[2])
        rows = c.execute(sys.argv[3]).fetchall()
        print(json.dumps(rows, default=str))


main()
