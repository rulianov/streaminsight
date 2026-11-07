#!/usr/bin/env bash
# G4: grow 20 -> 40 Mb/s with NO restart. The generator steps its rate (no reconnect). Within 90 s of the step: pod spec and containerStatuses[0].resources show the 40 Mb/s model,
# cgroup memory.max equals the new limit, status.sizing.bitrateBps 40000000. Over the whole step: same pod uid, restartCount 0, same KV boot and receiver_pid, no sample with bitrate 0,
# packet counter monotonic, no RECEIVER_RESTART, 0 socket drops. VARIANT=safety: 20 -> 100 Mb/s with model-grow disabled (operator config sizing.growBand=1000): the safety trigger fires at 80 % and no OOM occurs.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
VARIANT="${VARIANT:-model}"; HIGH=$([[ "$VARIANT" == safety ]] && echo 100 || echo 40)
tools_up || { bad tools; finish; exit 1; }
gen_up g4 20; mkcr c13-g4 c13-g4 "$(gen_url g4)" expected=20000000 seconds=60
wait_for 150 Running cr_running c13-g4 || bad "not Running"
echo "  waiting for the 10 min ring-fill guard"; sleep 620
pod=$(active_pod c13-g4); uid=$(pod_uid "$pod"); before=$(spec_res "$pod"); echo "  before $before"
drv d_kv.py SOURCE_STATE_SHADOW c13-g4 | tee "$LOCAL/g4-before.txt"
# continuity sampler in the background while the step happens
KI exec si13-drv -- sh -c "rm -f /work/g4.out; python -I /work/d_continuity.py SOURCE_STATE_SHADOW c13-g4 150 1 > /work/g4.out 2>&1 &"
sleep 5; t0=$(date +%s); gen_rate g4 $HIGH; echo "  step to $HIGH Mb/s at $(date -u +%T)"
if [[ "$VARIANT" == safety ]]; then
  wait_for 120 "safety trigger" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g4 -o jsonpath='{.status.sizing.lastResizeReason}') == safety-grow ]]" && ok "safety-grow fired" || bad "no safety-grow"
else
  wait_for 90 "grown to 40 Mb/s" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g4 -o jsonpath='{.status.sizing.bitrateBps}') == 40000000 && \$(kubectl -n $ING_NS get livesource c13-g4 -o jsonpath='{.status.sizing.applied}') == true ]]" \
    && ok "status.sizing.bitrateBps 40000000 applied within 90 s ($(( $(date +%s) - t0 )) s)" || bad "not grown within 90 s"
fi
after=$(spec_res "$pod"); applied=$(applied_res "$pod"); echo "  after  $after"
check "pod spec changed (limit first, then requests)" test "$before" != "$after"
check "containerStatuses[0].resources equals the spec" test "$after" = "$applied"
lim=$(echo "$after" | jq -r '.limits.memory'); want=$(python3 -c "
import re,sys
v=sys.argv[1]; n=int(re.match(r'\d+',v).group()); print(n*1024*1024 if v.endswith('Mi') else n)" "$lim")
check "cgroup memory.max equals the new limit ($lim)" test "$(cgroup_max "$pod")" = "$want"
check "same pod uid, restartCount 0" bash -c "[[ \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.metadata.uid}') == '$uid' && \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.status.containerStatuses[0].restartCount}') == 0 ]]"
sleep 60; out=$(KI exec si13-drv -- cat /work/g4.out); echo "$out" | sed 's/^/  /'
[[ "$(echo "$out" | grep -c '^FAIL')" -eq 0 ]] && ok "continuity: boot/receiver_pid/uid stable, never 0, packets monotonic, no receiver restart" || bad "continuity sampler reported failures"
check "no RECEIVER_RESTART alarm for the source" bash -c "! kubectl -n $ING_NS logs $pod --since=15m | grep -q RECEIVER_RESTART"
check "0 socket drops (kernel counter in the pod netns / publisher_drops)" bash -c "kubectl -n $ING_NS exec $pod -- cat /proc/net/udp | awk 'NR>1{d+=\$NF}END{exit d>0}'"
check "si_pod_resize_total counted limit and request steps" bash -c "awk -v v=\"$(metric 'si_pod_resize_total\{.*result="ok"')\" 'BEGIN{exit !(v>=2)}'"
finish
