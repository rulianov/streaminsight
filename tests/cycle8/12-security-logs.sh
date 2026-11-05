#!/usr/bin/env bash
# Security and log hygiene for scte35-service (api, ingest) and legacy-bridge-scte35: non-root, dropped capabilities, read-only root, read-only legacy mount, service account, Service types,
# no secrets in env literals / logs / metrics / error bodies; log levels (errors and warnings listed). The password is read into a shell variable and only ever compared, never printed.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
chk_pod() { # ns label description
  local j; j=$(K -n "$1" get pods -l "$2" -o json | jq '.items[0]')
  [[ "$(jq -r '.spec.securityContext.runAsNonRoot' <<<"$j")" == true && "$(jq -r '.spec.securityContext.runAsUser' <<<"$j")" == 10001 ]] && ok "$3: runAsNonRoot, uid 10001" || bad "$3: user"
  [[ "$(jq -r '.spec.securityContext.seccompProfile.type' <<<"$j")" == RuntimeDefault ]] && ok "$3: seccomp RuntimeDefault" || bad "$3: seccomp"
  jq -e '[.spec.containers[]|.securityContext|(.allowPrivilegeEscalation==false and .readOnlyRootFilesystem==true and (.capabilities.drop==["ALL"]) and ((.privileged//false)==false))]|all' <<<"$j" >/dev/null && ok "$3: no privilege escalation, read-only root, capabilities drop ALL, not privileged" || bad "$3: container securityContext"
  [[ "$(jq -r '.spec.automountServiceAccountToken' <<<"$j")" == false ]] && ok "$3: service account token not mounted" || bad "$3: SA token mounted"
  [[ "$(jq -r '.spec.hostNetwork // false' <<<"$j")" == false && "$(jq -r '.spec.hostPID // false' <<<"$j")" == false ]] && ok "$3: no host network / PID" || bad "$3: host namespaces"
  jq -e '[.spec.containers[].env[]?|select(.value!=null)|.value|test("://[^ ]*:[^ ]*@")]|any|not' <<<"$j" >/dev/null && ok "$3: no credential literal in env (DB URI comes from a Secret)" || bad "$3: credential literal in env"
  jq -e '[.spec.volumes[]?|select(.hostPath!=null)]|length==0' <<<"$j" >/dev/null && ok "$3: no hostPath volumes" || bad "$3: hostPath"
}
chk_pod $STG_NS app.kubernetes.io/component=api,app.kubernetes.io/name=scte35-service "scte35-service-api"
chk_pod $STG_NS app.kubernetes.io/component=ingest,app.kubernetes.io/name=scte35-service "scte35-service-ingest"
chk_pod $ING_NS app.kubernetes.io/name=legacy-bridge-scte35 "legacy-bridge-scte35"
# legacy volume read-only
KI get pods -l app.kubernetes.io/name=legacy-bridge-scte35 -o json | jq -e '[.items[0].spec.volumes[]|select(.persistentVolumeClaim!=null)|.persistentVolumeClaim.readOnly]|all' >/dev/null && ok "bridge: PVC legacy-core-data referenced readOnly" || bad "bridge PVC not readOnly"
KI get pods -l app.kubernetes.io/name=legacy-bridge-scte35 -o json | jq -e '[.items[0].spec.containers[0].volumeMounts[]|select(.mountPath|test("streamscope"))|.readOnly]|all' >/dev/null && ok "bridge: legacy data volumeMount readOnly" || bad "bridge mount not readOnly"
out=$(KI exec deploy/legacy-bridge-scte35 -- sh -c 'id -u; touch /var/lib/streamscope/si8-write-test 2>&1; echo rc=$?; touch /si8-root-write 2>&1; echo rc=$?; grep CapEff /proc/self/status' 2>&1)
echo "$out" | sed 's/^/    /'
grep -q '^10001$' <<<"$out" && ok "bridge runs as uid 10001" || bad "bridge uid"
[[ "$(grep -c 'rc=1' <<<"$out")" == 2 ]] && ok "bridge cannot write to the legacy volume nor to its root filesystem" || bad "bridge can write somewhere!"
grep -q 'CapEff:.*0000000000000000' <<<"$out" && ok "bridge CapEff = 0" || bad "bridge capabilities not dropped"
out=$(KS exec deploy/scte35-service-api -- sh -c 'id -u; touch /si8-root-write 2>&1; echo rc=$?; grep CapEff /proc/self/status' 2>&1); echo "$out" | sed 's/^/    /'
grep -q '^10001$' <<<"$out" && grep -q 'rc=1' <<<"$out" && grep -q 'CapEff:.*0000000000000000' <<<"$out" && ok "api: uid 10001, read-only root, CapEff 0" || bad "api exec checks"
# Services: ClusterIP only
for s in "$STG_NS scte35-service-api" "$ING_NS legacy-bridge-scte35"; do set -- $s; [[ "$(K -n $1 get svc $2 -o jsonpath='{.spec.type}')" == ClusterIP ]] && ok "Service $2 is ClusterIP" || bad "Service $2 type"; done
[[ -z "$(K get httproute -A -o json | jq -r '.items[]|select(.metadata.name|test("scte35"))|.metadata.name')" ]] && ok "no HTTPRoute exposes scte35-service (route OFF)" || bad "route exists"
# secrets: password never in logs / metrics
pw=$(KS get secret scte35-service-db -o jsonpath='{.data.uri}' | base64 -d | sed -E 's#^[^:]+://[^:]+:([^@]+)@.*#\1#')
leak=0
for t in "$STG_NS deploy/scte35-service-api" "$STG_NS deploy/scte35-service-ingest" "$ING_NS deploy/legacy-bridge-scte35"; do set -- $t
  K -n $1 logs $2 --all-containers --tail=-1 2>/dev/null | grep -q -F -- "$pw" && { leak=1; echo "    password found in logs of $2"; }
  K -n $1 logs $2 --all-containers --tail=-1 2>/dev/null | grep -q -E 'postgres(ql)?://' && { leak=1; echo "    connection URI found in logs of $2"; }
done
for m in "scte35-service-api.$STG_NS" "scte35-service-ingest.$STG_NS"; do :; done
[[ $leak == 0 ]] && ok "no password and no connection URI in the logs of api, ingest, bridge" || bad "secret material in logs"
body=$(drv d_tool.py metrics api; drv d_tool.py metrics ingest; drv d_tool.py metrics bridge); grep -q -F -- "$pw" <<<"$body" && bad "password in /metrics" || ok "no password in /metrics (api, ingest, bridge)"
unset pw
# error bodies do not leak driver / SQL / paths
drv_checks d_leak.py
# log levels
for t in "$STG_NS deploy/scte35-service-api" "$STG_NS deploy/scte35-service-ingest" "$ING_NS deploy/legacy-bridge-scte35"; do set -- $t
  K -n $1 logs $2 --tail=-1 2>/dev/null | jq -rR 'fromjson? | select(.level=="error" or .level=="warning") | "\(.level) \(.event) \(.error // "" | .[0:100])"' 2>/dev/null | sort | uniq -c | sed "s#^#    $2: #"
done
errs=$(K -n $STG_NS logs deploy/scte35-service-api --tail=-1 2>/dev/null | jq -rR 'fromjson? | select(.level=="error")|.event' | wc -l | tr -d ' ')
[[ "$errs" == 0 ]] && ok "scte35-service-api log has 0 error lines" || bad "scte35-service-api log has $errs error lines"
finish
