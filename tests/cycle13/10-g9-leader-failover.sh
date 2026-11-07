#!/usr/bin/env bash
# G9: delete the leader pod: the standby holds the Lease within 20 s, 0 probe restarts. (The graceful release lets the standby take over faster; kill -9 is G8.)
source "$(dirname "$0")/common.sh"
restart_sum() { KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add'; }
export -f restart_sum
r0=$(restart_sum); old=$(leader_pod); echo "  leader $old"; check "two operator pods exist" test "$(op_pods | wc -l | tr -d ' ')" -ge 2
t0=$(date +%s.%N); KS delete pod "$old" --wait=false >/dev/null
wait_for 30 "new holder" bash -c "[[ -n \$(kubectl -n $STG_NS get lease source-controller -o jsonpath='{.spec.holderIdentity}') && \$(kubectl -n $STG_NS get lease source-controller -o jsonpath='{.spec.holderIdentity}') != $old ]]"
t1=$(date +%s.%N); awk -v a="$t0" -v b="$t1" 'BEGIN{printf "  standby holds the Lease after %.1f s\n", b-a}'; check "Lease taken within 20 s" awk -v a="$t0" -v b="$t1" 'BEGIN{exit !(b-a<=20)}'
check "si_leader 1 on the new leader" bash -c "[[ \"\$(KS get --raw /api/v1/namespaces/$STG_NS/pods/\$(kubectl -n $STG_NS get lease source-controller -o jsonpath='{.spec.holderIdentity}'):8080/proxy/metrics | awk '/^si_leader /{print \$2}')\" == 1 ]]"
sleep 30; check "0 probe container restarts" test "$(restart_sum)" = "$r0"
check "all 13 real CRs still Running" bash -c "[[ \$(kubectl -n $ING_NS get livesource -o json | jq '[.items[]|select(.metadata.name|startswith(\"c13-\")|not)|select(.status.phase==\"Running\")]|length') -ge 13 ]]"
finish
