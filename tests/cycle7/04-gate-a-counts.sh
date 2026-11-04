#!/usr/bin/env bash
# 8.3 item 1 (Gate A counts): for closed windows [S, U] of 2 h, 1 h, 15 min and 1 min (clamped to the bridge window start): SQL-L (SQLite mode=ro on the read-only PVC)
# vs the PostgreSQL database of alarm-service (read-only) vs the aggregation of P /api/alarms/summary: counts per (stream, code, priority), total, min/max ts, exact (id, ts) set,
# natural-key duplicates. Needs GATE_A_MIN_S (7200) of bridge window to count as "Gate A over >= 2 h"; otherwise it reports the clamped result as INCOMPLETE.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
wait_lag 120 || bad "not caught up"
b=$(bstatus); wst=$(echo "$b" | jq .window_start_ts)
sleep 11
U=$(python3 -c "import time;print(time.time()-10)")
age=$(python3 -c "print(int($U-$wst))")
for w in 7200 3600 900 60; do
  S=$(python3 -c "print(max($wst+1, $U-$w))")
  sqll s_dump.py "$S" "$U" | drv_checks d_counts.py "$S" "$U" "${w}s"
done
S=$(python3 -c "print($wst+1)")
sqll s_dump.py "$S" "$U" | drv_checks d_counts.py "$S" "$U" "full(${age}s)"
if [[ $age -ge $GATE_A_MIN_S ]]; then ok "Gate A window length ${age} s >= ${GATE_A_MIN_S} s"; else echo "  INCOMPLETE: bridge window is only ${age} s old (< ${GATE_A_MIN_S} s); rerun this script after the 2 h mark"; bad "Gate A not yet over >= 2 h (${age} s)"; fi
finish
