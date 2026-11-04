#!/usr/bin/env bash
# 24 h soak evaluation (design 8.4). Reads ConfigMap cycle7-soak-results (hourly records) and, when >= 24 h of window have passed, runs the exact comparison (8.3 counts and set
# equality) on [window_start_ts + 60 s, now - 10 s] and on 24 hourly sub-windows. Prints "SOAK NOT COMPLETE" while less than 24 h have passed.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
b=$(bstatus); wst=$(echo "$b" | jq .window_start_ts); age=$(python3 -c "import time;print(round((time.time()-$wst)/3600,2))")
cm=$(KS get cm cycle7-soak-results -o json)
recs=$(echo "$cm" | jq -c '[.data|to_entries[]|select(.key|startswith("h-"))|.value|fromjson]|sort_by(.hour_end)')
n=$(echo "$recs" | jq length); pass=$(echo "$recs" | jq '[.[]|select(.pass==true)]|length'); skipped=$(echo "$recs" | jq '[.[]|select(.skipped!=null)]|length')
echo "  window age ${age} h; hourly records: $n ($pass pass, $skipped skipped before the window)"
echo "$recs" | jq -r '.[]|"  \(.hour_end|todate) rows L/P \(.rows_L // "-")/\(.rows_P // "-") equal=\(.counts_equal // "-") idts=\(.idts_equal // "-") dups=\(.dups_natural_key // "-") recv-ts p99/max \(.recv_minus_ts.p99 // "-")/\(.recv_minus_ts.max // "-") ae_mismatch=\(.service.mismatched_blocks // "-") lag=\(.service.ingest_lag_s // "-") resets=\(.bridge.tail_resets_total) events_bytes=\(.events_stream.bytes // "-") pass=\(.pass)"'
fails=$(echo "$recs" | jq '[.[]|select(.pass==false)]|length'); [[ "$fails" == 0 ]] && ok "no failing hourly record ($n records)" || bad "$fails failing hourly records"
echo "$recs" | jq -e '[.[]|.recv_minus_ts.max // 0]|max < 3' >/dev/null && ok "server-side received_at - ts max < 3 s in every recorded hour" || echo "  NOTE: some hour had received_at - ts max >= 3 s (compare with the fault log: bridge restarts / outages)"
echo "  fault log (windows in which the tests injected faults on the real pipeline; a row with received_at - ts >= 3 s inside one is expected):"; echo "$cm" | jq -r '.data|to_entries[]|select(.key|startswith("fault"))|"    \(.key): \(.value)"' | sort
if python3 -c "import sys; sys.exit(0 if $age >= 24.0 else 1)"; then
  sleep 12; U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+60)")
  counts_check "$S" "$U" "SOAK final window"
  drv_checks d_parity.py --windows full,2h,1h,15m,1m
  for h in $(seq 0 23); do s=$(python3 -c "print($wst+60+$h*3600)"); e=$(python3 -c "print(min($U, $wst+60+($h+1)*3600-0.001))"); sqll s_dump.py "$s" "$e" | drv d_counts.py "$s" "$e" "hour$h" | grep -q 'FAIL' && bad "hour $h differs" || true; done
  ok "24 hourly sub-windows compared (any differing hour reported above)"
  [[ "$(pstats | jq '.mismatched_blocks')" == 0* ]] && ok "antientropy_mismatched_blocks 0 at the end" || bad "mismatched blocks at the end: $(pstats | jq .mismatched_blocks)"
  [[ "$n" -ge 23 ]] && ok "$n hourly records" || bad "only $n hourly records"
else
  echo "  SOAK NOT COMPLETE: the bridge window is ${age} h old; 24 h are reached at $(python3 -c "import time,datetime; print(datetime.datetime.fromtimestamp($wst+86400).strftime('%F %T %Z'))"). Rerun this script then."
  bad "24 h soak not complete (${age} h)"
fi
finish
