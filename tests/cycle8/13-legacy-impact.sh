#!/usr/bin/env bash
# 10.7 impact on legacy-core: /api/health p95 with the scte35 bridge up vs down (regression <= 10%), bridge_read_txn_seconds p99 for BOTH bridges, legacy-core untouched.
# Scaling the scte35 bridge to 0 and back is a short fault on the real pipeline (resumes from KV; logged in the soak fault log). The alarm bridge is only read.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
if [[ -z "${ONLY_METRICS:-}" ]]; then
fault_begin legacy-impact-bridge-down
res() { grep '^RESULT' | awk '{print $3}'; }
up1=$(drv d_load.py health 300 up1 | tee /dev/stderr | res)
KI scale deploy/legacy-bridge-scte35 --replicas=0 >/dev/null; KI wait --for=delete pod -l app.kubernetes.io/name=legacy-bridge-scte35 --timeout=60s >/dev/null 2>&1; sleep 3
dn=$(drv d_load.py health 300 down | tee /dev/stderr | res)
KI scale deploy/legacy-bridge-scte35 --replicas=1 >/dev/null; KI rollout status deploy/legacy-bridge-scte35 --timeout=120s >/dev/null 2>&1; wait_lag 90 && ok "scte35 bridge back (scaled 0 -> 1) and caught up" || bad "bridge not caught up after scale"
sleep 3; up2=$(drv d_load.py health 300 up2 | tee /dev/stderr | res)
fault_end
python3 - "$up1" "$dn" "$up2" <<'PY' && ok "legacy /api/health p95: bridge up ${up1}/${up2} ms vs down ${dn} ms (<= 10% or < 1 ms absolute difference)" || bad "legacy /api/health regressed: up ${up1}/${up2} ms down ${dn} ms"
import sys
u1, d, u2 = map(float, sys.argv[1:4])
up = max(u1, u2)
sys.exit(0 if (up <= d * 1.10 or up - d < 1.0) else 1)
PY
fi
for b in "scte35:legacy-bridge-scte35" "alarms:legacy-bridge"; do
  n=${b%%:*}; svc=${b#*:}
  txt=$(drv d_tool.py http "http://$svc.$ING_NS.svc.cluster.local/metrics")
  cnt=$(echo "$txt" | awk '/^bridge_read_txn_seconds_count/{print $2}'); sum=$(echo "$txt" | awk '/^bridge_read_txn_seconds_sum/{print $2}'); mx=$(echo "$txt" | awk '/^bridge_read_txn_seconds_max/{print $2}')
  mean=$(python3 -c "print(round($sum/$cnt*1000,2))")
  echo "  [$n] bridge_read_txn_seconds: count=$cnt mean=${mean} ms max=$(python3 -c "print(round($mx*1000,1))") ms (summary metric: no histogram, so no p99; max since process start)"
  python3 -c "import sys; sys.exit(0 if $mean <= 10 and $mx <= 0.1 else 1)" && ok "[$n] read transaction mean ${mean} ms <= 10 ms and max <= 100 ms" || bad "[$n] read txn mean ${mean} ms max $mx s"
done
lc=$(KI get pods -l app.kubernetes.io/name=legacy-core -o jsonpath='{.items[0].status.containerStatuses[0].restartCount}'); [[ "$lc" == 0 ]] && ok "legacy-core restarts still 0" || bad "legacy-core restarted ($lc)"
finish
