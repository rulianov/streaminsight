#!/usr/bin/env bash
# G2: a spec edit replaces the pod within 5 s (make-before-break for `cni`: the old pod keeps receiving); a `position`-only edit changes no pod uid; CR delete removes the pod.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g2 5; mkcr c13-g2 c13-g2 "$(gen_url g2)" expected=5000000 seconds=10
wait_for 120 Running cr_running c13-g2 || bad "not Running"
old=$(active_pod c13-g2); uid=$(pod_uid "$old"); echo "  old $old $uid"
t0=$(date +%s.%N); patch_spec c13-g2 '{"captureSeconds":20}'
wait_for 30 "second pod" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g2 --no-headers | wc -l) -ge 2 ]]"; t1=$(date +%s.%N)
awk -v a="$t0" -v b="$t1" 'BEGIN{printf "  new pod created %.1f s after the edit\n", b-a}'
check "replacement pod created within 5 s of the edit" awk -v a="$t0" -v b="$t1" 'BEGIN{exit !(b-a<=5)}'
check "old pod still receiving while the new one starts" bash -c "[[ \$(kubectl -n $ING_NS get pod $old -o jsonpath='{.status.phase}') == Running ]]"
wait_for 90 "old pod gone" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g2 --no-headers | wc -l) -eq 1 ]]" && ok "make-before-break finished: one pod" || bad "two pods remain"
new=$(active_pod c13-g2); check "new pod is the active one and a different uid" test "$(pod_uid "$new")" != "$uid"
check "KV shows exactly the new pod active" bash -c "[[ \"\$(kubectl -n $ING_NS exec si13-drv -- env NATS_URL=nats://nats.$DATA_NS.svc:4222 python -I /work/d_kv.py SOURCE_STATE_SHADOW c13-g2 | awk '{print \$9}')\" == True ]]"
uid2=$(pod_uid "$new"); patch_spec c13-g2 '{"position":9100}'; sleep 8
check "position-only edit: same pod uid, no new pod" bash -c "[[ \"\$(kubectl -n $ING_NS get pod $new -o jsonpath='{.metadata.uid}')\" == '$uid2' && \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g2 --no-headers | wc -l) -eq 1 ]]"
check "position-only edit reached the pod annotation" bash -c "kubectl -n $ING_NS get pod $new -o jsonpath='{.metadata.annotations.streaminsight\.io/spec}' | jq -e '.position==9100'"
rmcr c13-g2; wait_for 60 "pod removed by GC" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g2 --no-headers 2>/dev/null | wc -l) -eq 0 ]]" && ok "CR delete removes the pod (ownerReference GC)" || bad "pod survived the CR"
finish
