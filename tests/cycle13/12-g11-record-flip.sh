#!/usr/bin/env bash
# G11: record flip on the fixture source: `record=probe` (with engine=probe) -> make-before-break to a pod with PROBE_SHADOW=false, KV SOURCE_STATE, non-shadow alarms, commands answered by
# exactly ONE pod throughout (sampled every 200 ms with request-reply; a duplicate would answer twice); back to legacy. `record=probe` with engine=legacy -> ConfigValid=False, no pod change.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
SID=c13-g11; CR=$(cr_of $SID)
gen_up g11 6; mkcr "$CR" $SID "$(gen_url g11)" expected=6000000 seconds=30 engine=probe
wait_for 150 Running cr_running "$CR" || bad "not Running"
old=$(active_pod "$CR"); uid0=$(pod_uid "$old")
KI exec si13-drv -- sh -c "rm -f /work/g11.out; python /work/d_responders.py $SID 90 > /work/g11.out 2>&1 &"
ann "$CR" streaminsight.io/record probe
wait_for 150 "new pod active with PROBE_SHADOW=false" bash -c "n=\$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=$CR -o json | jq -r '[.items[]|select(.metadata.annotations[\"streaminsight.io/active\"]==\"true\")|select(.spec.containers[0].env[]|select(.name==\"PROBE_SHADOW\" and .value==\"false\"))]|length'); [[ \$n == 1 ]]" \
  && ok "record pod active (PROBE_SHADOW=false)" || bad "no record pod"
wait_for 60 "old pod deleted" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=$CR --no-headers | wc -l) -eq 1 ]]"; new=$(active_pod "$CR")
check "the pod was replaced (new uid)" test "$(pod_uid "$new")" != "$uid0"
check "KV SOURCE_STATE has the entry, shadow=False, running" bash -c "[[ \"\$(kubectl -n $ING_NS exec si13-drv -- env NATS_URL=nats://nats.$DATA_NS.svc:4222 python /work/d_kv.py SOURCE_STATE $CR | awk '{print \$3, \$10}')\" == 'running False' ]]"
wait_for 60 "responder result" bash -c "kubectl -n $ING_NS exec si13-drv -- grep -q 'no gap' /work/g11.out"; out=$(KI exec si13-drv -- cat /work/g11.out); echo "$out" | sed 's/^/  /'
check "responder sampler produced a result" grep -q "requests" <<<"$out"
check "commands answered by exactly one pod throughout (0 duplicates, at most 1 miss window per cutover)" bash -c "! echo '$out' | grep -q '^FAIL'"
echo "== back to legacy record"; ann "$CR" streaminsight.io/record legacy
wait_for 150 "shadow pod active" bash -c "n=\$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=$CR -o json | jq -r '[.items[]|select(.metadata.annotations[\"streaminsight.io/active\"]==\"true\")|select(.spec.containers[0].env[]|select(.name==\"PROBE_SHADOW\" and .value==\"true\"))]|length'); [[ \$n == 1 ]]" && ok "back to a shadow pod" || bad "no shadow pod"
echo "== record=probe with engine=legacy is invalid"
ann "$CR" streaminsight.io/engine legacy; ann "$CR" streaminsight.io/record probe; before=$(pod_uid "$(active_pod "$CR")"); sleep 15
check "ConfigValid=False RecordNeedsEngineProbe" bash -c "[[ \"\$(cond $CR ConfigValid)\" == 'False RecordNeedsEngineProbe' ]]"
check "no pod change" test "$(pod_uid "$(active_pod "$CR")")" = "$before"
finish
