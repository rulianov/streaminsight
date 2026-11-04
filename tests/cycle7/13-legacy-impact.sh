#!/usr/bin/env bash
# legacy-core impact check (as T0): /api/health latency (p50/p95/p99) measured from the cluster with the bridge DOWN (before), UP (during, incl. the 60 s digest passes) and after; regression <= 10 %.
# The bridge is scaled to 0 for the baseline (a short publish gap, repaired by catch-up); legacy-core itself is not touched. Also: -wal size, no SQLITE_BUSY lines in the bridge log.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
fault_begin bridge-scaled-to-0
SEC="${IMPACT_S:-240}"
cat > "${TMPDIR:-/tmp}/d_health.py" <<'PY'
import sys, time
from lib7 import L, http_req, pct
n, lat, bad = int(sys.argv[1]), [], 0
end = time.time() + n
while time.time() < end:
    s, h, b, t = http_req(L, "/api/health", timeout=10)
    lat.append(t)
    bad += s != 200
    time.sleep(0.2)
print(f"{len(lat)} {bad} {pct(lat, .5) * 1000:.2f} {pct(lat, .95) * 1000:.2f} {pct(lat, .99) * 1000:.2f} {max(lat) * 1000:.2f}")
PY
KS exec -i si7-drv -- sh -c 'cat > /work/d_health.py' < "${TMPDIR:-/tmp}/d_health.py"
KI scale deploy legacy-bridge --replicas=0 >/dev/null; KI wait --for=delete pod -l app.kubernetes.io/name=legacy-bridge --timeout=60s >/dev/null 2>&1; sleep 3
trap 'KI scale deploy legacy-bridge --replicas=1 >/dev/null 2>&1' EXIT
before=$(drv d_health.py "$SEC"); echo "  before (bridge down): n bad p50 p95 p99 max = $before"
KI scale deploy legacy-bridge --replicas=1 >/dev/null; KI rollout status deploy/legacy-bridge --timeout=120s >/dev/null
sleep 5; during=$(drv d_health.py "$SEC"); echo "  during (bridge up):   n bad p50 p95 p99 max = $during"
after=$(drv d_health.py 60); echo "  after  (bridge up, 60 s): $after"
b95=$(echo $before | awk '{print $4}'); d95=$(echo $during | awk '{print $4}'); bb=$(echo $before | awk '{print $2}'); db=$(echo $during | awk '{print $2}')
python3 -c "import sys; sys.exit(0 if $d95 <= max($b95*1.10, $b95+2.0) else 1)" && ok "legacy /api/health p95 before $b95 ms, during $d95 ms: regression within 10 % (or 2 ms absolute noise)" || bad "legacy /api/health p95 $b95 -> $d95 ms"
[[ "$bb" == 0 && "$db" == 0 ]] && ok "no failed health requests before / during" || bad "failed health requests: $bb / $db"
wal=$(sqll s_dump.py version >/dev/null; K -n "$ING_NS" exec si7-sqll -- sh -c 'ls -l /var/lib/streamscope/streamscope.db-wal 2>/dev/null' | awk '{print $5}'); echo "  -wal size now: ${wal:-n/a} bytes"
KI logs deploy/legacy-bridge --tail=3000 2>/dev/null | grep -ci 'busy\|locked\|cantopen\|ioerr' | { read n; [[ "$n" == 0 ]] && ok "no SQLITE_BUSY / locked / CANTOPEN / IOERR in the bridge log" || bad "$n lock-related lines in the bridge log"; }
dm=$(ssh -o ConnectTimeout=10 "$NODE_SSH" 'sudo journalctl -k --since "-60min" --no-pager 2>/dev/null | grep "apparmor=\"DENIED\"" | grep -c "comm=\"python\|comm=\"legacy\|sqlite"; true' 2>/dev/null | tail -1)
[[ "$dm" == 0 ]] && ok "no apparmor DENIED lines for python / legacy / sqlite processes in the kernel log (last 60 min; other DENIED lines are signal denials of the scratch nats-server / sh)" || bad "apparmor DENIED lines from the bridge or legacy: $dm"
wait_lag 120 && ok "bridge and service caught up after the baseline gap" || bad "not caught up"
finish
