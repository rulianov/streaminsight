#!/usr/bin/env bash
# G12 (the sampler counts only pods that are NOT Terminating: an old pod being deleted after its replacement took over is not 'mid-replacement'): rollout / rollback (plan 5.5). A new probe image tag (NEW_IMAGE: the same build re-tagged is enough) is set in ProbeRollout `default`; all sources are replaced at 5 % maxUnavailable,
# callers and multicast make-before-break, no telemetry gap above 5 s for any source; then the old image is set again and every pod returns to it. Needs: NEW_IMAGE (full reference).
source "$(dirname "$0")/common.sh"
[[ -n "${NEW_IMAGE:-}" ]] || { echo "set NEW_IMAGE=<ecr>/streaminsight/probe-worker:<other tag of the same build>"; exit 2; }
tools_up || { bad tools; finish; exit 1; }
OLD_IMAGE=$(KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq -r '[.items[].spec.containers[0].image]|group_by(.)|max_by(length)|.[0]')
echo "  old $OLD_IMAGE"; echo "  new $NEW_IMAGE"
apply_rollout() { cat <<YAML | KI apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: ProbeRollout
metadata: { name: default }
spec: { image: "$1", maxUnavailablePercent: 5, strategy: auto, paused: ${2:-false} }
YAML
}
apply_rollout "$OLD_IMAGE" ; sleep 20
total=$(KI get pods -l app.kubernetes.io/managed-by=source-controller --no-headers | wc -l | tr -d ' ')
KI exec si13-drv -- sh -c "rm -f /work/g12.out; python /work/d_gaps.py ${GAPS_S:-420} > /work/g12.out 2>&1 &"
t0=$(date +%s); apply_rollout "$NEW_IMAGE"
peak=0; for i in $(seq 1 240); do two=$(KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items|map(select(.metadata.deletionTimestamp==null and .status.phase!="Failed" and .status.phase!="Succeeded"))|group_by(.metadata.labels["streaminsight.io/cr"])[]|select(length>1)]|length'); (( two > peak )) && peak=$two
  [[ "$(KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq -r --arg i "$NEW_IMAGE" '[.items[]|select(.spec.containers[0].image!=$i)]|length')" == 0 ]] && break; sleep 5; done
echo "  rollout took $(( $(date +%s) - t0 )) s; at most $peak sources replaced at the same time (limit ceil(5 % of $total) = $(( (total * 5 + 99) / 100 )))"
check "every pod runs the new image" bash -c "[[ \$(kubectl -n $ING_NS get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq -r --arg i '$NEW_IMAGE' '[.items[]|select(.spec.containers[0].image!=\$i)]|length') == 0 ]]"
check "never more than 5 % (at least one) of the sources mid-replacement" test "$peak" -le $(( (total * 5 + 99) / 100 ))
check "ProbeRollout.status complete" bash -c "[[ \$(kubectl -n $ING_NS get proberollout default -o jsonpath='{.status.phase}') == Complete ]]" || echo "  (status is written on the resync tick; wait up to 10 min)"
echo "== rollback"; apply_rollout "$OLD_IMAGE"
wait_for 1500 "all pods back on the old image" bash -c "[[ \$(kubectl -n $ING_NS get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq -r --arg i '$OLD_IMAGE' '[.items[]|select(.spec.containers[0].image!=\$i)]|length') == 0 ]]" && ok "rollback restored the previous image" || bad "rollback incomplete"
wait_for $(( ${GAPS_S:-420} + 60 )) "gap sampler result" bash -c "kubectl -n $ING_NS exec si13-drv -- grep -q watched /work/g12.out"; out=$(KI exec si13-drv -- cat /work/g12.out); echo "$out" | sed 's/^/  /'
[[ "$out" != *watched* ]] && bad "sampler produced no result" || { [[ "$out" == *"FAIL"* ]] && bad "a source had a telemetry gap above 5 s" || ok "no telemetry gap above 5 s during rollout and rollback"; }
check "shadow restarts of the 13 sources: 0 container restarts" bash -c "[[ \$(kubectl -n $ING_NS get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add') == 0 ]]"
finish
