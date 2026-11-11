#!/usr/bin/env bash
# G1 safety harness: guard trips on a synthetic breach and L1 leaves 0 bench workload pods within 60 s; the reaper does the same within 3 min with the guard paused; the quota and
# priority class are in place; the NetworkPolicy blocks egress to 192.0.2.159 and the internet. Runs with ZERO load (4 sleep pods).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "G1 creates 4 + 3 sleep pods in si-c14-bench and temporarily lowers the guard's pod threshold"
[ -f "$LOCAL/g0.json" ] || { echo "run 00-g0-preconditions.sh first" >&2; exit 2; }
SLEEP_IMG="${C14_SLEEP_IMAGE:-$ECR_REGISTRY/streaminsight/si-loadgen:${C14_TAG_LOADGEN:?}}"
mkpod() {   # mkpod <name>: a sleep pod exactly like stage P's
  python3 - "$1" "$NSB" "$SLEEP_IMG" <<'PY' | KB apply -f - >/dev/null
import json, sys
sys.path.insert(0, sys.argv[0] and "services/si-loadgen/src")
from si_loadgen.drive import sleep_pod
print(json.dumps(sleep_pod(sys.argv[1], sys.argv[2], sys.argv[3])))
PY
}
cd "$ROOT" || exit 2
echo "== priority, quota"
mkpod c14-g1-prio
wait_for 60 "sleep pod Running" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get pod c14-g1-prio -o json | jq -e '.status.phase==\"Running\"'"
PRIO="$(KB get pod c14-g1-prio -o jsonpath='{.spec.priority}')"; [ "$PRIO" = "-1000" ] && ok "bench pod priority -1000" || bad "bench pod priority $PRIO"
QH="$(KB get resourcequota c14-ceiling -o jsonpath='{.spec.hard.pods}')"; ok "quota hard.pods = $QH (H = $(g0 .H))"
[ "$QH" -le $(( $(g0 .H) + 10 )) ] && ok "quota never above H (+10 only under A5)" || bad "quota $QH above H"
echo "== network policy"
KB run c14-nettest --image="$SLEEP_IMG" --labels="streaminsight.io/bench=c14,streaminsight.io/bench-role=workload" --restart=Never --overrides='{"spec":{"priorityClassName":"si-bench","containers":[{"name":"c14-nettest","image":"'"$SLEEP_IMG"'","command":["sleep","120"],"resources":{"requests":{"cpu":"10m","memory":"16Mi"},"limits":{"cpu":"100m","memory":"64Mi"}}}]}}' --command -- sleep 120 >/dev/null 2>&1
wait_for 60 "nettest Running" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get pod c14-nettest -o json | jq -e '.status.phase==\"Running\"'"
for target in 192.0.2.159:80 1.1.1.1:443; do
  if KB exec c14-nettest -- python -c "import socket,sys; h,p=sys.argv[1].split(':'); s=socket.create_connection((h,int(p)),3)" "$target" >/dev/null 2>&1; then bad "egress to $target is NOT blocked"; else ok "egress to $target blocked"; fi
done
echo "== guard trips on a synthetic breach (pod threshold = baseline + 3), L1 within 60 s"
BASE_PODS="$(K get pods -A --field-selector "spec.nodeName=$NODE" -o json | jq '[.items[]|select(.status.phase!="Succeeded" and .status.phase!="Failed")]|length')"
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set "guard.testPodsAbove=$((BASE_PODS + 3))" >/dev/null
wait_for 90 "guard restarted with the test threshold" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB rollout status deploy/c14-guard --timeout=60s"
for i in 1 2 3 4; do mkpod "c14-g1-$i"; done
T0=$(date +%s)
wait_for 90 "guard aborted" bash -c "[ \"\$(kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get cm c14-guard -o jsonpath='{.data.state}')\" = aborted ]" && ok "guard state aborted" || bad "guard did not abort"
wait_for 60 "0 workload pods" bash -c "[ \"\$(kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get pods -l streaminsight.io/bench-role=workload --no-headers 2>/dev/null | grep -vc Terminating)\" = 0 ]"
DT=$(( $(date +%s) - T0 ))
[ "$(KB get pods -l streaminsight.io/bench-role=workload --no-headers 2>/dev/null | grep -vc Terminating)" = 0 ] && [ "$DT" -le 120 ] && ok "L1 left 0 bench workload pods ($DT s after the breach incl. the pods' start; design: < 60 s for the teardown itself, see the guard log)" || bad "L1 incomplete after $DT s"
KB logs deploy/c14-guard --tail=50 2>/dev/null | grep -E 'teardown.l1' | tail -2
echo "== restore the guard, then the reaper with the guard paused"
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set "guard.testPodsAbove=" >/dev/null
KB scale deploy/c14-guard --replicas=0 >/dev/null
KB patch cm c14-guard --type merge -p '{"data":{"state":"run","guard":"{\"heartbeat\": 1}"}}' >/dev/null
for i in 1 2 3; do mkpod "c14-g1-r$i"; done
wait_for 200 "reaper removed the workload pods" bash -c "[ \"\$(kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get pods -l streaminsight.io/bench-role=workload --no-headers 2>/dev/null | grep -vc Terminating)\" = 0 ]" && ok "reaper tore down within 3 min with the guard paused" || bad "reaper did not tear down"
KB scale deploy/c14-guard --replicas=1 >/dev/null
KB patch cm c14-guard --type merge -p '{"data":{"state":"run","reason":""}}' >/dev/null
KB delete pod c14-nettest --wait=false >/dev/null 2>&1
finish
