#!/usr/bin/env bash
# Soft check: legacy-core inputs are receiving (>=1 multicast and >=1 SRT) with 0 socket drops.
# Uses GET /api/status (the monolith has no GET /api/streams; POST /api/streams is a write and is never sent).
# Run again after 30 min to confirm "0 drops over 30 min" (socket_drops_total is cumulative since input start).
# Requires the production config seeded (config.existingSecret).
source "$(dirname "$0")/common.sh"
json=$(curl -s --max-time 20 "$GATEWAY_URL/api/status") || { bad "cannot query /api/status"; finish; exit 1; }
echo "$json" | python3 -c '
import json,sys
d=json.load(sys.stdin)
items=d.get("streams",[])
mc=srt=drops=0
for s in items:
    url=str(s.get("url",""))
    live = s.get("status")=="running" and float(s.get("last_packet_at") or 0) > 0
    sd = int(s.get("socket_drops_total") or 0)
    print("INFO:", s.get("id"), url.split("?")[0], "enabled=",s.get("enabled"), "status=",s.get("status"), "socket_drops_total=", sd, "rcvbuf=", s.get("rcvbuf_bytes"))
    if live:
        drops += sd
        if url.startswith("udp://"): mc+=1
        if url.startswith(("srt://","rist://")): srt+=1
print("LIVE multicast=%d srt/rist=%d total_socket_drops=%d" % (mc,srt,drops))
sys.exit(0 if (mc>=1 and srt>=1 and drops==0) else 1)' && ok ">=1 live multicast and >=1 live SRT input, 0 socket drops" || bad "need >=1 live multicast and >=1 live SRT input with 0 socket drops"
finish
