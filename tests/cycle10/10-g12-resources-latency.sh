#!/usr/bin/env bash
# G12: leader at 50 alarms/s and 2,000 scratch KV keys at 0.5 Hz: CPU < 0.5 core, RSS < 256 MiB. Real staging alarms through a scratch rule (inputs = all, P1): ts -> mock p99 < 5 s.
source "$(dirname "$0")/common.sh"
echo "== load"
mock_reset; settings channels=aaaaaaaa extra='{"group_window_s":5,"max_per_minute":60,"inputs":[]}'
drv_bg load rate=50 seconds=120 keys=2000 > "$LOCAL/g12-load.log" 2>&1 &
lp=$!; sleep 60
top="$(K top pod -n "$SCR" -l "app.kubernetes.io/instance=$REL" --no-headers | sort -k2 -r | head -1)"
echo "  busiest pod: $top"
cpu="$(awk '{gsub(/m/,"",$2); print $2}' <<<"$top")"; mem="$(awk '{gsub(/Mi/,"",$3); print $3}' <<<"$top")"
check "leader CPU < 500m (got ${cpu}m)" test "${cpu:-9999}" -lt 500
check "leader RSS < 256 MiB (got ${mem} Mi)" test "${mem:-9999}" -lt 256
wait "$lp"
echo "== latency of real staging alarms"
mock_reset; settings channels=aaaaaaaa extra='{"group_window_s":0,"max_per_minute":60,"inputs":[]}'
echo "  collecting real P1 alarms for ${WINDOW:-1800} s (set WINDOW to change)"; sleep "${WINDOW:-1800}"
drv latency n=30
finish
