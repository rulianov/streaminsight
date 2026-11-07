#!/usr/bin/env bash
# G8: operator crash/restart idempotence. `kill -9` the leader (delete --force --grace-period=0) (i) mid-resize, (ii) mid-make-before-break, (iii) idle. After takeover: 0 probe container
# restarts, the set of pod uids changes only by the interrupted replace, the resize completes once (sizing unchanged by the second leader), status equals the pre-crash computation,
# and a full resync with nothing changed makes 0 writes (si_api_writes_total stays flat; the tester also counts API audit entries by field manager on the node).
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
snap() { KI get pods -o json | jq -r '[.items[]|select(.metadata.labels["app.kubernetes.io/managed-by"]=="source-controller")|.metadata.uid]|sort|join(",")'; }
restart_sum() { KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add'; }
export -f restart_sum snap
crash() { local l; l=$(leader_pod); KS delete pod "$l" --force --grace-period=0 >/dev/null 2>&1; wait_for 60 "new leader" bash -c "[[ -n \$(kubectl -n $STG_NS get lease source-controller -o jsonpath='{.spec.holderIdentity}') && \$(kubectl -n $STG_NS get lease source-controller -o jsonpath='{.spec.holderIdentity}') != $l ]]"; }
gen_up g8 20; mkcr c13-g8 c13-g8 "$(gen_url g8)" expected=20000000 seconds=60
wait_for 150 Running cr_running c13-g8 || bad "not Running"; sleep 620
r0=$(restart_sum); u0=$(snap)
echo "== (iii) idle crash"; before=$(cr_json c13-g8 | jq -c '.status|del(.conditions[].lastTransitionTime)'); crash; sleep 45
check "(iii) no probe restarts, same pods" bash -c "[[ \$(restart_sum 2>/dev/null) == '$r0' ]]" ; check "(iii) pod uid set unchanged" test "$(snap)" = "$u0"
check "(iii) status unchanged" test "$(cr_json c13-g8 | jq -c '.status|del(.conditions[].lastTransitionTime)')" = "$before"
echo "== (i) crash mid-resize"; gen_rate g8 ${STEP:-40}
wait_for 150 "limit step sent" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g8 -o jsonpath='{.items[0].spec.containers[0].resources.limits.memory}') != \$(echo '$(spec_res "$(active_pod c13-g8)")' | jq -r .limits.memory) ]]"
crash; wait_for 120 "sizing applied by the new leader" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g8 -o jsonpath='{.status.sizing.applied}') == true ]]" && ok "(i) the resize completed after the takeover" || bad "(i) resize not completed"
echo "  (i) diag: sizing=$(KI get livesource c13-g8 -o jsonpath='{.status.sizing}') restart_sum=$(restart_sum) r0=$r0"
check "(i) 40 Mb/s model applied once, 0 restarts" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g8 -o jsonpath='{.status.sizing.bitrateBps}') == ${EXPECT:-40000000} && \$(restart_sum) == '$r0' ]]"
echo "== (ii) crash mid-make-before-break"; old=$(active_pod c13-g8); patch_spec c13-g8 '{"captureSeconds":45}'
wait_for 30 "second pod" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g8 --no-headers | wc -l) -ge 2 ]]"; crash
wait_for 150 "one pod" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g8 --no-headers | wc -l) -eq 1 ]]" && ok "(ii) replacement finished by the new leader" || bad "(ii) two pods remain"
check "(ii) the old pod is gone, exactly one pod active" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g8 -o json | jq '[.items[]|select(.metadata.annotations[\"streaminsight.io/active\"]==\"true\")]|length') == 1 && -z \$(kubectl -n $ING_NS get pod $old -o name 2>/dev/null) ]]"
echo "== full resync writes nothing"
metrics_raw | grep "^si_api_writes_total" | sed "s/^/  before: /"; w0=$(metric 'si_api_writes_total'); sleep $((${RESYNC_WAIT:-660})); w1=$(metric 'si_api_writes_total'); metrics_raw | grep "^si_api_writes_total" | sed "s/^/  after:  /"
echo "  si_api_writes_total $w0 -> $w1 over a resync period"; check "0 writes in a full resync with nothing changed" test "$w0" = "$w1"
finish
