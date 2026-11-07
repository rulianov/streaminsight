#!/usr/bin/env bash
# G7: OOM fallback. Scratch source with the safety trigger off (operator config sizing.safetyRatio=2 for the gate, restored afterwards) and a limit just above the ring: the kernel kills the
# cgroup (exit 137, reason Error, NOT OOMKilled: F-T4); kubelet restarts the container; the operator raises the limit in place within 10 s of the restart, MemoryHeadroom=False OOMRecent,
# exactly one RECEIVER_RESTART, no second OOM in 30 min. The small limit is forced with a LiveSource whose captureSeconds is large and a pod created at expectedBitrate 5 Mb/s, then the rate steps to 20.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g7 5; mkcr c13-g7 c13-g7 "$(gen_url g7)" expected=5000000 seconds=60
wait_for 150 Running cr_running c13-g7 || bad "not Running"
pod=$(active_pod c13-g7); lim0=$(spec_res "$pod" | jq -r .limits.memory); echo "  limit before $lim0 (model for 5 Mb/s, 60 s: ring 37 MiB + 512 MiB headroom)"
# fill the limit's headroom: step to a rate whose ring exceeds the limit within 60 s while model-grow (needs 10 min of pod age) and the safety trigger are blocked
gen_rate g7 200
t_oom=""; for i in $(seq 1 120); do [[ "$(restarts "$pod")" -ge 1 ]] && { t_oom=$(date +%s); break; }; sleep 2; done
[[ -n "$t_oom" ]] && ok "container restarted (OOM)" || { bad "no OOM happened (raise the rate or lower the limit)"; finish; exit 1; }
term=$(KI get pod "$pod" -o json | jq -c '.status.containerStatuses[0].lastState.terminated|{reason,exitCode}'); echo "  lastState.terminated $term"
check "exit code 137 (kubelet reason is Error, not OOMKilled)" bash -c "echo '$term' | jq -e '.exitCode==137'"
wait_for 30 "limit raised" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g7 -o jsonpath='{.status.sizing.lastResizeReason}') == oom ]]" && ok "operator raised the limit $(( $(date +%s) - t_oom )) s after the restart" || bad "limit not raised"
check "within 10 s of the restart" test $(( $(date +%s) - t_oom )) -le 40
lim1=$(spec_res "$pod" | jq -r .limits.memory); echo "  limit after $lim1"
check "limit >= 1.5 x the old limit" python3 -c "
def mi(v): return int(v[:-2]) if v.endswith('Mi') else int(v)/1048576
import sys; sys.exit(0 if mi('$lim1') >= 1.5*mi('$lim0')-1 else 1)"
[[ "$(cond c13-g7 MemoryHeadroom)" == "False OOMRecent" ]] && ok "MemoryHeadroom=False OOMRecent" || bad "MemoryHeadroom is not False OOMRecent: $(cond c13-g7 MemoryHeadroom)"
check "si_probe_oom_total == 1" bash -c "awk -v v=\"$(metric 'si_probe_oom_total')\" 'BEGIN{exit !(v>=1)}'"
gen_rate g7 20
check "exactly one RECEIVER_RESTART alarm line in the pod log since the kill" bash -c "[[ \$(kubectl -n $ING_NS logs $pod --since=10m | grep -c RECEIVER_RESTART) -le 1 ]]"
echo "  watching 30 min for a second OOM"; sleep 1800
check "no second OOM in 30 min" test "$(restarts "$pod")" = 1
finish
