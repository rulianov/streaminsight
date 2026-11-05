"""Small in-cluster helper: d_tool.py bstatus | pstats | caughtup [bridge-svc p-svc] | http <url> [method] | metric <host:port> <prefix> | metrics <bridge|ingest|api>"""
import json
import sys

from lib8 import B, P, http_req, jget

ING = "scte35-service-ingest.streaminsight-staging.svc.cluster.local"


def main():
    cmd = sys.argv[1]
    if cmd == "bstatus":
        print(json.dumps(jget(B, "/status")[1]))
    elif cmd == "pstats":
        print(json.dumps(jget(P, "/v1/scte35/stats")[1]))
    elif cmd == "http":
        from urllib.parse import urlparse
        u = urlparse(sys.argv[2])
        s, h, b, t = http_req((u.hostname, u.port or 80), u.path + ("?" + u.query if u.query else ""), sys.argv[3] if len(sys.argv) > 3 else "GET",
                              body=({"confirmation": "DELETE", "scope": "all"} if len(sys.argv) > 4 and sys.argv[4] == "purge-all" else None))
        sys.stdout.write(b.decode(errors="replace") + "\n")
        sys.exit(0 if s == 200 else 1)
    elif cmd == "caughtup":
        bt = (sys.argv[2], 80) if len(sys.argv) > 2 else B
        pt = (sys.argv[3], 80) if len(sys.argv) > 3 else P
        b = jget(bt, "/status")[1]
        s = jget(pt, "/v1/scte35/stats")[1]
        ok = b and s and b.get("lag_s", 99) < 2 and (b.get("cursor_id") or 0) >= (b.get("legacy_max_id") or 0) and s.get("ingest_lag_s") is not None and s["ingest_lag_s"] < 2 and not b.get("last_error") and not s.get("ingest_status_stale") and s.get("ingest_lag_messages", 0) < 5
        print(json.dumps({"bridge": b, "stats": s}))
        sys.exit(0 if ok else 1)
    elif cmd == "metric":
        h, p = sys.argv[2].split(":")
        txt = http_req((h, int(p)), "/metrics")[2].decode()
        print(sum(float(l.split()[-1]) for l in txt.splitlines() if l.startswith(sys.argv[3]) and not l.startswith("#")))
    elif cmd == "metrics":
        tgt = {"bridge": B, "ingest": (ING, 8080), "api": P}[sys.argv[2]]
        print(http_req(tgt, "/metrics")[2].decode())


main()
