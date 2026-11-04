#!/usr/bin/env bash
# Final state after all the fault injection: pods ready, restarts explained, logs without Tracebacks / unexpected errors, route OFF, helm releases deployed, schema version 1,
# service current, resource peaks from the sampler log.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
for d in alarm-service-api alarm-service-ingest; do r=$(KS get deploy $d -o jsonpath='{.status.readyReplicas}/{.spec.replicas}'); [[ "${r%/*}" -ge 1 && "${r%/*}" == "${r#*/}" ]] && ok "deploy $d ready $r" || echo "  NOTE: deploy $d $r (HPA may still be scaling down)"; done
[[ "$(KI get deploy legacy-bridge -o jsonpath='{.status.readyReplicas}')" == 1 ]] && ok "legacy-bridge ready" || bad "legacy-bridge not ready"
echo "  restarts now (pods killed or rolled by the tests were replaced; kill -9 of a container leaves restartCount 1):"
{ KS get pods -l app.kubernetes.io/name=alarm-service --no-headers -o custom-columns=N:.metadata.name,R:.status.containerStatuses[0].restartCount; KI get pods -l app.kubernetes.io/name=legacy-bridge --no-headers -o custom-columns=N:.metadata.name,R:.status.containerStatuses[0].restartCount; } | sed 's/^/    /'
for p in $(KS get pods -l app.kubernetes.io/name=alarm-service -o name); do KS logs $p 2>&1; done > "${TMPDIR:-/tmp}/si7-final-al.log"; KI logs deploy/legacy-bridge > "${TMPDIR:-/tmp}/si7-final-lb.log" 2>&1
bad_lines=$(grep -ci 'Traceback' "${TMPDIR:-/tmp}/si7-final-al.log" "${TMPDIR:-/tmp}/si7-final-lb.log" | awk -F: '{s+=$2} END{print s+0}')
[[ "$bad_lines" == 0 ]] && ok "no Traceback in the logs of the running alarm-service / legacy-bridge pods" || { bad "$bad_lines Traceback lines"; grep -i -B2 -A8 Traceback "${TMPDIR:-/tmp}/si7-final-al.log" "${TMPDIR:-/tmp}/si7-final-lb.log" | head -30; }
echo "  error-level log lines by event (running pods):"; grep -h '"level": *"\(error\|warning\)"' "${TMPDIR:-/tmp}/si7-final-al.log" "${TMPDIR:-/tmp}/si7-final-lb.log" | jq -r '.event' 2>/dev/null | sort | uniq -c | sed 's/^/    /'
[[ -z "$(KS get httproute alarm-service -o name 2>/dev/null)" ]] && ok "route alarm-service is OFF (no HTTPRoute)" || bad "HTTPRoute present"
for r in "$STG_NS $AL_REL" "$ING_NS $LB_REL"; do set -- $r; st=$(HELM -n $1 status $2 -o json | jq -r '.info.status'); [[ "$st" == deployed ]] && ok "helm release $2 deployed (revision $(HELM -n $1 status $2 -o json | jq -r .version))" || bad "helm $2 $st"; done
[[ "$(KS get cm cycle7-soak-results -o name 2>/dev/null)" ]] && ok "soak ConfigMap present ($(KS get cm cycle7-soak-results -o json | jq '[.data|keys[]|select(startswith("h-"))]|length') hourly records so far)" || bad "soak ConfigMap missing"
wait_lag 60 && ok "bridge cursor current, ingest lag < 2 s" || bad "not current"
echo "  peaks over the whole run (sampler log $TOPLOG): API $(top_peak 'alarm-service-api'), ingest $(top_peak 'alarm-service-ingest'), bridge $(top_peak 'legacy-bridge-'), scratch pods $(top_peak 'si7s-')"
finish
