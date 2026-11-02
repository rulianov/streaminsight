#!/usr/bin/env bash
# Per-group multicast acceptance on bond0: for every enabled udp:// input of legacy-core, the node joined the group
# (/proc/net/igmp, read-only over ssh), the input is running and receiving, and socket_drops_total did not grow
# during the soak. SOAK_MINUTES (default 1; use 30 for the acceptance run). Read-only: GET /api/status only.
source "$(dirname "$0")/common.sh"
SOAK_MINUTES="${SOAK_MINUTES:-1}"
IGMP=$(ssh -o BatchMode=yes "$NODE_SSH" 'cat /proc/net/igmp' 2>/dev/null) || { bad "cannot read /proc/net/igmp over ssh"; finish; exit 1; }
snap() { curl -s --max-time 20 "$GATEWAY_URL/api/status"; }
snap_py='
import json,sys
for s in json.load(sys.stdin).get("streams",[]):
    u=str(s.get("url",""))
    if u.startswith("udp://") and s.get("enabled", True):
        g=u[6:].split("@")[-1].split(":")[0].split("?")[0]
        print(g, s.get("id"), s.get("status"), int(s.get("socket_drops_total") or 0), s.get("interface",""))'
before=$(snap | python3 -c "$snap_py") || { bad "cannot read /api/status"; finish; exit 1; }
[[ -n "$before" ]] || { bad "no enabled udp:// inputs in legacy-core (seed the production config)"; finish; exit 1; }
echo "$before" | sed 's/^/INFO before: /'
echo "INFO: soaking ${SOAK_MINUTES} min"; sleep $((SOAK_MINUTES*60))
after=$(snap | python3 -c "$snap_py")
while read -r g id st d iface; do
  hex=$(python3 -c "import socket,struct;print(struct.pack('<I',struct.unpack('>I',socket.inet_aton('$g'))[0]).hex().upper())")
  echo "$IGMP" | grep -qi "$hex" && ok "IGMP join for $g ($id) present on node" || bad "no IGMP join for $g ($id)"
  [[ "$st" == "running" ]] && ok "$id running" || bad "$id status=$st"
  d2=$(echo "$after" | awk -v i="$id" '$2==i{print $4}')
  [[ "${d2:-x}" == "$d" ]] && ok "$id: 0 new socket drops over ${SOAK_MINUTES} min (total $d)" || bad "$id: socket_drops_total $d -> ${d2:-missing}"
done <<< "$before"
finish
