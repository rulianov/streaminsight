#!/usr/bin/env python3
"""Write a streamscope config.json for the cycle 31 SRT benchmark: mkconfig.py <out> <http_port> <per_port> [ports...]
Identical for both modes except http_port. Data root /opt/si-c31/data (same absolute path native and in the container)."""
import json, sys
PORTS = [55007, 55005, 55011, 55003, 60001, 55001, 55008, 55006, 55009, 55012, 55004, 55002, 55010, 55013]
out, http, per = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
ports = [int(p) for p in sys.argv[4:]] or PORTS
streams = []
for k in range(per):
    for p in ports:
        streams.append({"id": f"p{p}-{k+1}", "name": f"SRT {p} #{k+1}", "url": f"srt://198.19.245.128:{p}",
                        "link_mode": "caller", "enabled": True})
json.dump({"http_port": http, "database": "/opt/si-c31/data/streamscope.db", "capture_dir": "/opt/si-c31/data/captures",
           "retention_days": 30, "streams": streams}, open(out, "w"), indent=1)
print(len(streams), "inputs ->", out)
