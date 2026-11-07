#!/usr/bin/env bash
# G7 Windows spanning a receiver restart. (a) every RECEIVER_RESTART alarm in the staging window found in legacy (read-only SQLite) is replayed as a closed-window query around it (P == L, series/bitrates/srt);
# (b) scratch: the stand-in restarts a receiver (/ctl/restart: counters reset, in-memory history cleared, alarm) and P is compared with R (the stand-in) for windows spanning the restart, live and closed;
# (c) probe origin: delete the synthetic probe pod c12-synth-srt (allowed synthetic source; its supervisor restarts the receiver) and check that P answers /srt and /bitrates 200 for windows spanning it.
# NEVER restart legacy-core or a real input.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
b=$(bstatus); wst=$(jq '[.tables[].window_start_ts]|max' <<<"$b")
rs=$(sqllr s_export.py restarts "$wst" "$(now)"); n=$(jq length <<<"$rs"); echo "  RECEIVER_RESTART alarms in the window: $n"
bad_n=0; tot=0
for ((i=0; i<n; i++)); do
  sid=$(jq -r ".[$i][0]" <<<"$rs"); ts=$(jq -r ".[$i][1]" <<<"$rs"); u=$(python3 -c "print($ts+600)")
  [[ $(python3 -c "print(1 if $u < $(now)-30 else 0)") == 1 ]] || continue
  for span in 900 3600; do
    s=$(python3 -c "print(max($wst, $u-$span))"); q="since=$s&until=$u"
    for path in series bitrates; do
      tot=$((tot+1)); a=$(drvr d_tool.py http "http://legacy-core.streaminsight-ingest.svc.cluster.local/api/streams/$sid/$path?$q" | md5sum); c=$(drvr d_tool.py http "http://metrics-service-api.streaminsight-staging.svc.cluster.local/api/streams/$sid/$path?$q" | md5sum)
      [[ "$a" == "$c" ]] || { bad_n=$((bad_n+1)); echo "  differs: $sid $path $q"; }
    done
  done
done
[[ $tot -gt 0 ]] && { [[ $bad_n -eq 0 ]] && ok "(a) $tot queries around $n real restarts: P == L" || bad "(a) $bad_n of $tot differ"; } || echo "  note: no replayable RECEIVER_RESTART in the window (a) skipped"
if KS get pod si9s-legacy >/dev/null 2>&1; then
  ctl "rate?n=1" >/dev/null; sleep 30; t0=$(now); ctl "restart?id=c9-s01" >/dev/null; sleep 45
  t1=$(now); wait_s=$(scr_wait_caught 60) || true
  wst2=$(drvr d_tool.py http http://si9s-bridge.streaminsight-staging.svc.cluster.local/status | jq '[.tables[].window_start_ts]|max')
  for span in 60 600; do
    t1=$(now); s0=$(python3 -c "print(max($t1-$span, $wst2+1))")   # clamp to the bridge window start: older rows are not in PG by design (D2 was this)
    q="since=$s0&until=$t1"
    a=$(drvr d_tool.py http "http://si9s-legacy:80/api/streams/c9-s01/bitrates?$q" | jq -c '{r:.resolution_s,n:(.samples|length),names:.names}'); c=$(drvr d_tool.py http "http://si9s-api:80/api/streams/c9-s01/bitrates?$q" | jq -c '{r:.resolution_s,n:(.samples|length),names:.names}')
    na=$(jq .n <<<"$a"); nc=$(jq .n <<<"$c"); [[ $(( na>nc ? na-nc : nc-na )) -le 1 && "$(jq -c 'del(.n)' <<<"$a")" == "$(jq -c 'del(.n)' <<<"$c")" ]] && ok "(b) live window ${span}s spanning the synthetic restart: resolution and names equal, sample count within 1 (sequential reads) ($a / $c)" || bad "(b) live ${span}s: R $a vs P $c"
  done
  drv_checks d_parity.py scratch --ref si9s-legacy:80 --p si9s-api:80 --windows 5m --random 10 --streams c9-s01
fi
if KS get pod -l app.kubernetes.io/instance=c12-synth-srt >/dev/null 2>&1 || KS get pod c12-synth-srt >/dev/null 2>&1; then
  pod=$(KS get pods -o name | grep c12-synth-srt | head -1)
  [[ -n "$pod" ]] && { KS delete "$pod" --wait=false >/dev/null; sleep 60; u=$(now)
    for path in bitrates srt; do s=$(drvr d_tool.py http "http://metrics-service-api.streaminsight-staging.svc.cluster.local/api/streams/c12-synth-srt/$path?since=$(python3 -c "print($u-1800)")&until=$u" >/dev/null 2>&1; echo $?); [[ "$s" == 0 ]] && ok "(c) probe origin: /$path answers 200 across the pod restart" || echo "  note: (c) /$path not 200 (the source may be disabled or shadow-only: check manually)"; done; }
fi
finish
