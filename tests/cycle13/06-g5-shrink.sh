#!/usr/bin/env bash
# G5: memory shrink with the user's cool-down (decision 14.1 #5). Operator config for this gate (helm upgrade --set config.sizing.shrinkAfterS=300 --set config.sizing.shrinkQuietAfterGrowS=300
# --set config.sizing.shrinkMinIntervalS=60 --set config.sizing.flapChanges=100 --set-string podAnnotations.rollout=g5; restore afterwards).
# Part 1: sized for 40 Mb/s, the rate dips to 12 Mb/s for 3 min (< the 5 min window) and recovers, three times -> NO resize at all, no pod annotation change.
# Part 2: the rate stays at 18 Mb/s for 7 min -> REQUESTS shrink to the 20 Mb/s model, the LIMIT is untouched (shrinkLimits=false), never below 1.1 x working set; 0 restarts, 0 OOM.
# Part 3 (optional, SHRINK_LIMITS=1 with config.sizing.shrinkLimits=true): the limit shrinks only if the working set allows; if the kubelet holds the resize InProgress the operator
# restores the limit after 5 min and shows Resized=False Error with the kubelet message. Reports the receiver RSS before/after (answers the glibc question of design 4.6).
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g5 40; mkcr c13-g5 c13-g5 "$(gen_url g5)" expected=40000000 seconds=60
wait_for 150 Running cr_running c13-g5 || bad "not Running"; sleep 620
pod=$(active_pod c13-g5); uid=$(pod_uid "$pod"); res0=$(spec_res "$pod"); rss0=$(KI exec "$pod" -- sh -c 'cat /sys/fs/cgroup/memory.stat | grep -E "^(anon|file) "' | tr '\n' ' '); echo "  start $res0  $rss0"
writes0=$(KI get pod "$pod" -o json | jq -c '[.metadata.annotations["streaminsight.io/last-resize"], .metadata.annotations["streaminsight.io/sized-bitrate-bps"]]')
[[ "${SKIP_P1:-0}" == 1 ]] || for n in 1 2 3; do gen_rate g5 12; sleep 180; gen_rate g5 40; sleep 120; done
check "Part 1: three dips shorter than the window: spec unchanged" test "$(spec_res "$pod")" = "$res0"
check "Part 1: no resize annotation written" test "$(KI get pod "$pod" -o json | jq -c '[.metadata.annotations["streaminsight.io/last-resize"], .metadata.annotations["streaminsight.io/sized-bitrate-bps"]]')" = "$writes0"
check "Part 1: no resize request counted" bash -c "awk -v v=\"$(metric 'si_pod_resize_total')\" 'BEGIN{exit !(v==0)}'" || echo "  (metric is cluster-wide: compare with the value before the gate if other gates ran)"
gen_rate g5 18; echo "  holding 18 Mb/s for $(( ${HOLD:-420} / 60 )) min"; sleep ${HOLD:-420}; wait_for 120 "shrink applied" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g5 -o jsonpath='{.status.sizing.lastResizeReason}') == shrink ]]"
res1=$(spec_res "$pod"); echo "  after $res1"
check "Part 2: requests shrank" test "$(echo "$res0" | jq -r .requests.memory)" != "$(echo "$res1" | jq -r .requests.memory)"
check "Part 2: the limit is untouched" test "$(echo "$res0" | jq -r .limits.memory)" = "$(echo "$res1" | jq -r .limits.memory)"
check "Part 2: status.sizing.bitrateBps 20000000" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g5 -o jsonpath='{.status.sizing.bitrateBps}') == 20000000 ]]"
check "Part 2: same uid, 0 restarts" bash -c "[[ \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.metadata.uid}') == '$uid' && \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.status.containerStatuses[0].restartCount}') == 0 ]]"
check "no OOM seen" bash -c "awk -v v=\"$(metric 'si_probe_oom_total')\" 'BEGIN{exit v>0}'"
rss1=$(KI exec "$pod" -- sh -c 'cat /sys/fs/cgroup/memory.stat | grep -E "^(anon|file) "' | tr '\n' ' '); echo "  RSS/cgroup before: $rss0"; echo "  RSS/cgroup after:  $rss1   (does the receiver anon memory fall after the bitrate drop?)"
if [[ "${SHRINK_LIMITS:-0}" == 1 ]]; then
  s=$(cond c13-g5 Resized); echo "  Resized: $s"; check "Part 3: Resized is True Applied, or False Error with the kubelet message after the 5 min revert" bash -c "[[ '$s' == 'True Applied' || '$s' == 'False Error' ]]"
fi
finish
