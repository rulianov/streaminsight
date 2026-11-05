#!/usr/bin/env bash
# 24 h soak evaluation (design 10.5). Reads ConfigMap cycle8-soak-results (hourly records written by CronJob cycle8-soak, installed by 15-soak-install.sh) and, when >= 24 h of bridge window have
# passed, runs the exact comparison (10.3 counts / sets / sha256) on [window_start_ts + 1, now - 10 s] and on 24 hourly sub-windows, the 10.4 queries against R and L on the whole window,
# and checks antientropy_mismatched_blocks = 0. Prints "SOAK NOT COMPLETE" while less than 24 h have passed. Needs the scratch reference pod (run 02-scratch-up.sh first, or scr_ref_up here).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
b=$(bstatus); wst=$(echo "$b" | jq .window_start_ts)
# a reset soak (15-soak-install.sh with SOAK_RESET=1) starts later than the bridge window: the window is the later of the two
sst=$(KS get cm cycle8-soak-results -o jsonpath='{.data.soak_start_ts}' 2>/dev/null); [[ -n "$sst" ]] && wst=$(python3 -c "print(max($wst, $sst))")
echo "  soak window start $wst ($(python3 -c "import datetime; print(datetime.datetime.utcfromtimestamp($wst).strftime('%F %T UTC'))")), reset marker: ${sst:-none}"
age=$(python3 -c "import time;print(round((time.time()-$wst)/3600,2))")
cm=$(KS get cm cycle8-soak-results -o json)
recs=$(echo "$cm" | jq -c '[.data|to_entries[]|select(.key|startswith("h-"))|.value|fromjson]|sort_by(.hour_end)')
recs=$(echo "$recs" | jq -c --argjson w "$wst" '[.[]|select(.hour_end > $w)]'); n=$(echo "$recs" | jq length); pass=$(echo "$recs" | jq '[.[]|select(.pass==true)]|length'); skipped=$(echo "$recs" | jq '[.[]|select(.skipped!=null)]|length')
echo "  window age ${age} h; hourly records: $n ($pass pass, $skipped skipped before the window)"
echo "$recs" | jq -r '.[]|"  \(.hour_end|todate) rows L/P \(.rows_L // "-")/\(.rows_P // "-") native=\(.native_in_hour // "-") counts=\(.counts_equal // "-") idts=\(.idts_equal // "-") data=\(.data_equal // "-") bytes=\(.list_bytes_equal // "-") dups=\(.dups_natural_key // "-") recv-ts p99/max \(.recv_minus_ts.p99 // "-")/\(.recv_minus_ts.max // "-") ae_mismatch=\(.service.mismatched_blocks // "-") lag=\(.service.ingest_lag_s // "-") resets=\(.bridge.tail_resets_total) events_bytes=\(.events_stream.bytes // "-") pass=\(.pass)"'
fails=$(echo "$recs" | jq '[.[]|select(.pass==false)]|length'); [[ "$fails" == 0 ]] && ok "no failing hourly record ($n records)" || bad "$fails failing hourly records"
echo "$recs" | jq -e '[.[]|.recv_minus_ts.max // 0]|max < 3' >/dev/null && ok "server-side received_at - ts max < 3 s in every recorded hour" || echo "  NOTE: some hour had received_at - ts max >= 3 s (compare with the fault log: bridge restarts / outages)"
echo "$recs" | jq -e '[.[]|.recv_minus_ts.p99 // 0]|max < 1' >/dev/null && ok "server-side received_at - ts p99 < 1 s in every recorded hour" || echo "  NOTE: some hour had received_at - ts p99 >= 1 s"
echo "  fault log (windows in which the tests injected faults on the real pipeline):"; echo "$cm" | jq -r '.data|to_entries[]|select(.key|startswith("fault"))|"    \(.key): \(.value)"' | sort
if python3 -c "import sys; sys.exit(0 if $age >= 24.0 else 1)"; then
  sleep 12; U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
  cnt() { local f out; f=$(mktemp); for i in 1 2 3 4; do sqll s_dump.py "$1" "$2" > "$f" 2>/dev/null && jq -e . "$f" >/dev/null 2>&1 && break; sleep 2; done
    out=$(K -n "$STG_NS" exec -i si8-drv -- python /work/d_counts.py "$1" "$2" "$3" < "$f" 2>&1); rm -f "$f"; printf '%s\n' "$out"; }
  out=$(cnt "$S" "$U" "SOAK final window"); printf '%s\n' "$out" | grep -v '^PASS:\|^FAIL:' | sed 's/^/  /'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  KS get pod si8s-ref >/dev/null 2>&1 || { scr_down >/dev/null 2>&1; KS create configmap si8s-scripts --from-file=w_legacy.py="$CDIR/w_legacy.py" >/dev/null && KS label cm si8s-scripts app.kubernetes.io/name=$SCR >/dev/null; scr_ref_up >/dev/null 2>&1; }
  drv_checks d_parity.py real --r si8s-ref --windows full,6h,1h,15m --random 200
  for h in $(seq 0 23); do s=$(python3 -c "print($wst+1+$h*3600)"); e=$(python3 -c "print(min($U, $wst+1+($h+1)*3600-0.001))"); cnt "$s" "$e" "hour$h" | grep -q 'FAIL' && bad "hour $h differs" || true; done
  ok "24 hourly sub-windows compared (any differing hour reported above)"
  mb=$(pstats | jq '.mismatched_blocks'); [[ "$mb" == 0* ]] && ok "antientropy_mismatched_blocks 0 at the end" || bad "mismatched blocks at the end: $mb"
  [[ "$n" -ge 23 ]] && ok "$n hourly records" || bad "only $n hourly records"
  # row counts at the end
  echo "  final stats: $(pstats | jq -c .)"
else
  echo "  SOAK NOT COMPLETE: the bridge window is ${age} h old; 24 h are reached at $(python3 -c "import datetime; print(datetime.datetime.utcfromtimestamp($wst+86400).strftime('%F %T UTC'))"). Rerun this script after the next :05 hourly record."
  bad "24 h soak not complete (${age} h)"
fi
finish
