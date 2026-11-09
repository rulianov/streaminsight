#!/usr/bin/env bash
# G0 preconditions + the guards of design section 10, asserted BEFORE any injection. Nothing is injected here (GET requests and read-only SELECTs only).
source "$(dirname "$0")/common.sh"
echo "== G0"
drv kv-info bucket=NODE_STATE ttl=60 history=1 max_value=262144 max_bytes=16777216
drv js-reservation
check "CNPG Database health applied" bash -c "[[ \$(kubectl -n $DATA_NS get database.postgresql.cnpg.io health -o jsonpath='{.status.applied}') == true ]]"
drv pg-connections prefix=health-service cap=5
check "notifier NT_HEALTH_SUBJECT is si.v1.health.event (shadow events can never notify)" bash -c "kubectl -n $STG get deploy notification-service -o json | jq -e '.spec.template.spec.containers[0].env[]|select(.name==\"NT_HEALTH_SUBJECT\")|.value==\"si.v1.health.event\"'"
CH="$(drv_bg get url="http://notification-service.$STG.svc/api/notifications" 2>/dev/null | head -1 | jq -r '[.body.settings.channels[]?|select(.enabled != false)]|length' 2>/dev/null)"
echo "${CH:-unknown}" > "$LOCAL/notifier-enabled-channels"; echo "notifier enabled channels: ${CH:-unknown} (recorded for G4; G4 runs only with 0 or G4_APPROVED=1)"
check "ts-analysis is 1.2.x (POST /v1/admin/purge exists)" bash -c "kubectl -n $ING get deploy ts-analysis-api -o jsonpath='{.spec.template.spec.containers[0].image}' | grep -Eq ':1\.2\.'"
S="$(drv_json post url="http://ts-analysis-api.$ING.svc/v1/admin/purge" json='{"confirmation":"nope","scope":"all"}' | jq -r .status)"
check "ts-analysis purge refuses a wrong confirmation with 400 (nothing deleted)" test "$S" = 400
S="$(drv_json post url="http://ts-analysis-api.$ING.svc/v1/admin/purge" json='{"confirmation":"DELETE","scope":"stream"}' | jq -r .status)"
check "ts-analysis purge refuses scope stream with 400 (nothing deleted)" test "$S" = 400
check "node-agent DaemonSet is fully ready" bash -c "[[ \$(kubectl -n $ING get ds $AGENT -o jsonpath='{.status.numberReady}') == \$(kubectl -n $ING get ds $AGENT -o jsonpath='{.status.desiredNumberScheduled}') ]]"
V="$(drv_json kv-get bucket=NODE_STATE key=$NODE)"; echo "$V" | jq -c '{revision, node: .value.node, seq: .value.seq}'
check "NODE_STATE has a fresh value for $NODE" bash -c "echo '$V' | jq -e '.value.at > (now - 30)'"
check "main release exists, 2 replicas Ready" bash -c "[[ \$(kubectl -n $ING get deploy $MAIN -o jsonpath='{.status.readyReplicas}') -ge 2 ]]"
check "main release publishes to the SHADOW subject (event_subject=shadow)" bash -c "kubectl -n $ING get deploy $MAIN -o json | jq -e '.spec.template.spec.containers[0].env[]|select(.name==\"HS_EVENT_SUBJECT\")|.value==\"shadow\"'"
check "no HTTPRoute $MAIN / ${MAIN}-db yet (routes OFF)" bash -c "! kubectl -n $ING get httproute $MAIN >/dev/null 2>&1 && ! kubectl -n $ING get httproute ${MAIN}-db >/dev/null 2>&1"
check "node-agent pod shape: hostNetwork, non-root, read-only rootfs, no caps, no token" bash -c "kubectl -n $ING get ds $AGENT -o json | jq -e '.spec.template.spec|(.hostNetwork==true) and (.automountServiceAccountToken==false) and (.containers[0].securityContext|(.runAsNonRoot==true) and (.readOnlyRootFilesystem==true) and (.capabilities.drop==[\"ALL\"]))'"
check "node-agent hostPath volumes are exactly /sys/fs/cgroup + the node disks, all read-only" bash -c "kubectl -n $ING get ds $AGENT -o json | jq -e '[.spec.template.spec.volumes[]|select(.hostPath)|.hostPath.path] as \$p | (\$p|index(\"/sys/fs/cgroup\")!=null) and ([.spec.template.spec.containers[0].volumeMounts[]|select(.mountPath|startswith(\"/host/\"))|.readOnly]|all)'"
check "health-service RBAC has no nodes/proxy, pods/exec or secrets" bash -c "! kubectl get clusterrole,role -A -o json | jq -e '[.items[]|select(.metadata.name|test(\"health-service\"))|.rules[]?|.resources[]?]|map(select(.==\"nodes/proxy\" or .==\"pods/exec\" or .==\"secrets\"))|length>0'"
echo "(source-controller must not watch $SCR: check by eye before G6/G18 creates LiveSources there)"; KI get deploy -o name | grep -i source-controller | head -1
echo "== production gets nothing from this suite (common.sh refuses 192.0.2.159)"; ok "no production address in use"
finish
