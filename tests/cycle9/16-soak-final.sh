#!/usr/bin/env bash
# 24 h soak evaluation. Reads ConfigMap cycle9-soak-results (hourly records of d_soak.py) and, when >= 24 h of window have passed, runs the exact comparison (G3 key sets per (stream, hour), all three tables) on
# [window_start + 1, now - 20 s], the G4-G6/G17 endpoint parity against L on the whole window (6h/24h windows), the lag gates (G9 real: p99 < 5 s and max < 5 s) and checks anti-entropy mismatches = 0.
# Prints "SOAK NOT COMPLETE" while less than 24 h have passed.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
b=$(bstatus); wst=$(jq '[.tables[].window_start_ts]|max' <<<"$b")
sst=$(KS get cm cycle9-soak-results -o jsonpath='{.data.soak_start_ts}' 2>/dev/null); [[ -n "$sst" ]] && wst=$(python3 -c "print(max($wst, $sst))")
age=$(python3 -c "import time; print(round((time.time()-$wst)/3600,2))")
cm=$(KS get cm cycle9-soak-results -o json)
recs=$(echo "$cm" | jq -c --argjson w "$wst" '[.data|to_entries[]|select(.key|startswith("h-"))|.value|fromjson|select(.hour_end > $w)]|sort_by(.hour_end)'); n=$(echo "$recs" | jq length)
echo "  window age ${age} h; hourly records: $n"
echo "$recs" | jq -r '.[]|"  \(.hour_end|todate) compared=\(.metrics_compared) mism=\(.metrics_mismatched|length) lag=\(.ingest.lag_s) status=\(.ingest.status) bridge_lag=\(.bridge.lag_s) probe_rows=\(.probe_rows) dups=\(.duplicates) wm_age=\(.rollup_watermark_age_s) overdue=\(.partitions_overdue) pass=\(.pass)"'
fails=$(echo "$recs" | jq '[.[]|select(.pass==false)]|length'); [[ "$fails" == 0 ]] && ok "no failing hourly record ($n records)" || bad "$fails failing hourly records"
echo "  fault log:"; echo "$cm" | jq -r '.data|to_entries[]|select(.key|startswith("fault"))|"    \(.key): \(.value)"' | sort
if python3 -c "import sys; sys.exit(0 if $age >= 24.0 else 1)"; then
  until=$(python3 -c "import time; print(time.time()-20)"); since=$(python3 -c "print($wst+1)")
  sqll s_export.py keys "$since" "$until" > /tmp/c9-final.json
  out=$(KS exec -i si9-drv -- python /work/d_counts.py "$since" "$until" "SOAK final window" < /tmp/c9-final.json 2>&1); rm -f /tmp/c9-final.json
  printf '%s\n' "$out" | grep -v '^PASS:\|^FAIL:' | sed 's/^/  /'; PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  drv_checks d_parity.py real --ref L --windows 6h,24h --random 10
  drv_checks d_lag.py "$(writer_ip):8080" --p99 5 --max 5
  [[ "$n" -ge 23 ]] && ok "$n hourly records" || bad "only $n hourly records"
  echo "  final stats: $(pstats | jq -c .)"
else
  echo "  SOAK NOT COMPLETE: the window is ${age} h old; 24 h are reached at $(python3 -c "import datetime; print(datetime.datetime.utcfromtimestamp($wst+86400).strftime('%F %T UTC'))")."
  bad "24 h soak not complete (${age} h)"
fi
finish
