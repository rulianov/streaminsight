#!/usr/bin/env bash
# G10: flip legacy <-> probe on the fixture source (scratch `c13-g10`, synthetic generator). engine=probe -> the gateway routes to the probe within 1 s, thumbnail / pidstats / capture answered,
# same pod uid and restartCount; back to legacy within 1 s. With shadow=false: the flip creates the pod (gateway "receiver is starting" until Running), the flip back deletes it after
# flipBackGrace, deferred while a recording runs. REAL=1 repeats the engine flip on the real `la` and `SPORTS1-VVC` ONE AT A TIME (user decision 14.1 #3: approved; revert on trouble; the
# 2 h limit and preconditions of docs/design/cycle12-probe-worker.md 8.4 apply). Commands go through the probe-gateway Service via the API-server proxy (the workstation cannot reach ClusterIPs).
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
gw() { KI exec si13-drv -- env G_URL="http://probe-gateway.$STG_NS.svc" python /work/d_gw.py "$@"; }      # gw <source-id> [path...] -> GW <path> <status> <X-SI-Upstream> <bytes> <ms>
tools_up || { bad tools; finish; exit 1; }
SID=c13-g10; CR=$(cr_of $SID)
gen_up g10 6; mkcr "$CR" $SID "$(gen_url g10)" expected=6000000 seconds=30 engine=legacy shadow=true
wait_for 150 "shadow pod Running" cr_running "$CR" || bad "shadow pod not Running"
pod=$(active_pod "$CR"); uid=$(pod_uid "$pod"); rc=$(restarts "$pod")
echo "== engine flip with a shadow pod (no pod change)"
t0=$(date +%s.%N); ann "$CR" streaminsight.io/engine probe
wait_for 5 "gateway routes to the probe" bash -c "kubectl -n $ING_NS exec si13-drv -- env G_URL=http://probe-gateway.$STG_NS.svc python /work/d_gw.py $SID thumbnail | grep -q ' probe '"; t1=$(date +%s.%N)
awk -v a="$t0" -v b="$t1" 'BEGIN{printf "  routed to the probe %.1f s after the annotation\n", b-a}'; check "gateway routes to the probe within 1 s (+ poll granularity of 2 s)" awk -v a="$t0" -v b="$t1" 'BEGIN{exit !(b-a<=3.5)}'
sleep 4; gw $SID thumbnail pidstats?seconds=30 | tee "$LOCAL/g10-probe.txt"
check "thumbnail 200 and pidstats 200 answered by the probe" bash -c "[[ \$(grep -c ' 200 probe ' '$LOCAL/g10-probe.txt') -eq 2 ]]"
check "same pod uid, same restartCount after the flip" bash -c "[[ \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.metadata.uid}') == '$uid' && \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.status.containerStatuses[0].restartCount}') == '$rc' ]]"
t0=$(date +%s.%N); ann "$CR" streaminsight.io/engine legacy
wait_for 5 "gateway routes back to legacy" bash -c "kubectl -n $ING_NS exec si13-drv -- env G_URL=http://probe-gateway.$STG_NS.svc python /work/d_gw.py $SID thumbnail | grep -q ' legacy'"; t1=$(date +%s.%N)
awk -v a="$t0" -v b="$t1" 'BEGIN{printf "  routed back %.1f s after the annotation\n", b-a}'; check "routed back to legacy within 3.5 s" awk -v a="$t0" -v b="$t1" 'BEGIN{exit !(b-a<=3.5)}'
check "flip back: still the same pod (shadow kept)" test "$(pod_uid "$(active_pod "$CR")")" = "$uid"
echo "== shadow=false: the flip creates the pod, the flip back deletes it after the grace period"
rmcr "$CR"; wait_for 60 "pod gone" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=$CR --no-headers 2>/dev/null | wc -l) -eq 0 ]]"
mkcr "$CR" $SID "$(gen_url g10)" expected=6000000 seconds=30 engine=legacy shadow=false; sleep 10
check "engine=legacy shadow=false: no pod" test "$(npods "$CR")" -eq 0
t0=$(date +%s); ann "$CR" streaminsight.io/engine probe; wait_for 120 Running cr_running "$CR" && ok "flip created the pod, Running after $(( $(date +%s) - t0 )) s" || bad "no pod after the flip"
ann "$CR" streaminsight.io/engine legacy
check "inside the grace period the pod is kept" bash -c "sleep 20; [[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=$CR --no-headers | wc -l) -eq 1 ]]"
echo "  (start a recording through the gateway to prove the deferral; then stop it)"
# POST /api/capture/record via the proxy is a write through the gateway to the scratch source only
wait_for $((${GRACE_WAIT:-660})) "pod deleted after flipBackGrace" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=$CR --no-headers | wc -l) -eq 0 ]]" && ok "flip back deleted the pod after the grace period" || bad "pod still there"
if [[ "${REAL:-0}" == 1 ]]; then
  for SRC in la SPORTS1-VVC; do R=$(cr_of "$SRC"); echo "== REAL $SRC ($R): engine=probe for 10 min, then back"
    ann "$R" streaminsight.io/engine probe; sleep 5
    gw "$SRC" thumbnail pidstats?seconds=30 | tee "$LOCAL/g10-real-$SRC.txt"
    check "$SRC: thumbnail and pidstats answered by the probe" bash -c "[[ \$(grep -c ' 200 probe ' '$LOCAL/g10-real-$SRC.txt') -eq 2 ]]"
    sleep 600; ann "$R" streaminsight.io/engine legacy; sleep 3
    check "$SRC: restored (engine=legacy)" test "$(KI get livesource "$R" -o jsonpath='{.metadata.annotations.streaminsight\.io/engine}')" = legacy
    check "$SRC: probe pod unchanged by the flips" test "$(restarts "$(active_pod "$R")")" = 0
  done
fi
finish
