#!/usr/bin/env bash
# G6: node full. (a) Infeasible: scratch CR sized above the node's allocatable (operator maxMemoryLimit raised for the gate) -> Resized=False Infeasible, pod unchanged and receiving.
# (b) Deferred (approved, user decision 14.1 #2, any window; the tester picks a quiet one and the trap removes the placeholders): low-priority placeholder pods request the node's
# remaining memory; a grow applies the LIMIT step, requests stay Deferred, status + si_resize_pending show it; placeholders removed -> applied without operator action, 0 restarts.
# (c) a new CR while full -> Unschedulable with the scheduler message, Running after the placeholders go.
source "$(dirname "$0")/common.sh"
fill_down() { KI delete pod -l streaminsight.io/fixture=cycle13-fill --ignore-not-found --wait=false >/dev/null; }
trap 'fill_down; cleanup_scratch' EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g6 20; mkcr c13-g6 c13-g6 "$(gen_url g6)" expected=20000000 seconds=60
wait_for 150 Running cr_running c13-g6 || bad "not Running"; sleep 620
pod=$(active_pod c13-g6); uid=$(pod_uid "$pod")
[[ "${SKIP_A:-0}" == 1 ]] && before=$(applied_res "$pod")
if [[ "${SKIP_A:-0}" != 1 ]]; then
echo "== (a) Infeasible"
# Needs the operator override for this gate: helm upgrade ... --set config.maxMemoryLimit=80Gi --set config.maxNodeFraction=2 --set-string podAnnotations.rollout=g6a (restore afterwards).
# A scratch CR with captureSeconds 3600 whose generator steps to 140 Mb/s: ring 3600 s x 140 / 8 = 61 GiB -> a request above the node's allocatable memory (62 GiB incl. everything else).
mkcr c13-g6a c13-g6a "$(gen_url g6)" expected=5000000 seconds=3600
wait_for 150 "g6a Running" cr_running c13-g6a || bad "g6a not Running"; sleep 620
podA=$(active_pod c13-g6a); before=$(applied_res "$podA"); gen_rate g6 140
wait_for ${A_WAIT:-240} "Infeasible" bash -c "[[ \"\$(kubectl -n $ING_NS get livesource c13-g6a -o json | jq -r '.status.conditions[]|select(.type==\"Resized\")|.reason')\" == Infeasible ]]" \
  && ok "Resized=False Infeasible: $(KI get livesource c13-g6a -o jsonpath='{.status.reason}')" || bad "no Infeasible"
check "pod unchanged in its requests and receiving (0 restarts)" bash -c "[[ \"\$(kubectl -n $ING_NS get pod $podA -o json | jq -r .status.containerStatuses[0].resources.requests.memory)\" == \"\$(echo '$before' | jq -r .requests.memory)\" && \$(kubectl -n $ING_NS get pod $podA -o jsonpath='{.status.containerStatuses[0].restartCount}') == 0 ]]"
gen_rate g6 20; rmcr c13-g6a; wait_for 120 "g6a pod gone" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g6a --no-headers | wc -l) -eq 0 ]]"
fi
[[ "${ONLY_A:-0}" == 1 ]] && { finish; exit $?; }
echo "== (b) Deferred"
free_mi=$(python3 - <<PY
import json, subprocess
out = json.loads(subprocess.run(["kubectl","get","pods","-A","--field-selector","spec.nodeName=$NODE_NAME","-o","json"],capture_output=True,text=True).stdout)
node = json.loads(subprocess.run(["kubectl","get","node","$NODE_NAME","-o","json"],capture_output=True,text=True).stdout)
def mem(v):
    import re
    n, u = re.match(r"(\d+)(\w*)", v).groups(); return int(n) * {"":1,"k":1000,"K":1000,"M":10**6,"G":10**9,"Ki":1024,"Mi":1024**2,"Gi":1024**3}[u]
used = sum(mem(c.get("resources",{}).get("requests",{}).get("memory","0")) for p in out["items"] if p["status"].get("phase") not in ("Succeeded","Failed") for c in p["spec"]["containers"])
print(int((mem(node["status"]["allocatable"]["memory"]) - used) / 1024**2))
PY
)
echo "  free (unrequested) memory on $NODE_NAME: ${free_mi} Mi; placeholders will take all but 100 Mi"
take=$((free_mi - 100)); per=$((take / 4))
for i in 1 2 3 4; do cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: c13-fill-$i, labels: { streaminsight.io/fixture: cycle13-fill } }
spec:
  priorityClassName: ${FILL_PRIORITY_CLASS:-}
  nodeName: $NODE_NAME
  restartPolicy: Never
  terminationGracePeriodSeconds: 0
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers: [ { name: p, image: $(probe_image), command: ["sleep","infinity"], securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }, resources: { requests: { cpu: 1m, memory: ${per}Mi }, limits: { memory: ${per}Mi } } } ]
YAML
done
wait_for 120 "placeholders Running" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/fixture=cycle13-fill --field-selector status.phase=Running --no-headers | wc -l) -eq 4 ]]" && ok "placeholders hold the node's free memory" || bad "placeholders not running"
gen_rate g6 40; wait_for 200 "limit step applied" bash -c "[[ \"\$(kubectl -n $ING_NS get pod $pod -o json | jq -r '.status.containerStatuses[0].resources.limits.memory')\" != \"\$(echo '$before' | jq -r .limits.memory)\" ]]" && ok "limit step applied while the node is full" || bad "limit step not applied"
T_DEF=$(date +%s); wait_for 60 "Deferred" bash -c "[[ \"\$(kubectl -n $ING_NS get livesource c13-g6 -o json | jq -r '.status.conditions[]|select(.type==\"Resized\")|.reason')\" == Deferred ]]" && ok "Resized=False Deferred: $(KI get livesource c13-g6 -o jsonpath='{.status.reason}')" || bad "requests not Deferred"
wait_for ${GAUGE_WAIT:-660} "si_resize_pending gauge (census runs on the resync tick)" bash -c "kubectl get --raw /api/v1/namespaces/$STG_NS/pods/\$(leader_pod):8080/proxy/metrics | grep -E '^si_resize_pending\{reason=\"Deferred\"\} [1-9]'" && ok "si_resize_pending{reason=Deferred} >= 1 after $(( $(date +%s) - ${T_DEF:-0} )) s" || bad "si_resize_pending{reason=Deferred} not >= 1"
echo "== (c) Unschedulable"
mkcr c13-g6new c13-g6new "$(gen_url g6)" expected=20000000 seconds=60
wait_for 60 "Unschedulable" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g6new -o jsonpath='{.status.phase}') == Unschedulable ]]" && ok "new CR Unschedulable: $(KI get livesource c13-g6new -o jsonpath='{.status.reason}')" || bad "not Unschedulable"
fill_down; wait_for 240 "requests applied" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g6 -o jsonpath='{.status.sizing.applied}') == true ]]" && ok "placeholders removed: applied without operator action" || bad "never applied"
wait_for 180 "new CR Running" cr_running c13-g6new && ok "new CR Running after the placeholders went" || bad "new CR still not Running"
check "the first pod: same uid, 0 restarts" bash -c "[[ \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.metadata.uid}') == '$uid' && \$(kubectl -n $ING_NS get pod $pod -o jsonpath='{.status.containerStatuses[0].restartCount}') == 0 ]]"
finish
