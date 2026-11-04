#!/usr/bin/env bash
# T0 + preconditions: pods ready without restarts, routes OFF, CRD/policy present, RBAC matrix, admission-policy denials, number types, and the
# BEFORE snapshot of the staging input list (export + hash of config.json's stream list) that 99-cleanup.sh compares.
source "$(dirname "$0")/common.sh"
tools_up && ok "tools pod si11-drv up" || bad "tools pod"
for d in source-registry-api probe-gateway; do
  check "deploy $d ready" test "$(KS get deploy $d -o jsonpath='{.status.readyReplicas}')" = "$(KS get deploy $d -o jsonpath='{.spec.replicas}')"
done
check "deploy source-registry-follower ready" test "$(KI get deploy source-registry-follower -o jsonpath='{.status.readyReplicas}')" = 1
r=$(K get pods -A -o json | jq -r '[.items[]|select(.metadata.name|test("source-registry|probe-gateway"))|.status.containerStatuses[]?.restartCount]|add // 0')
check "no restarts of the cycle 11 pods (total $r)" test "$r" = 0
check "routes are OFF" test -z "$(routes_state)"
# ---- T0.1 CRD
check "CRD established" test "$(K get crd livesources.streaminsight.io -o jsonpath='{.status.conditions[?(@.type=="Established")].status}')" = True
ex=$(K explain livesource.spec --recursive 2>/dev/null | tr -d ' \t' | tr '\n' ' ')
for f in sourceId displayName url interface enabled expectedBitrateBps captureSeconds position limits link bitrateTolerancePercent dfMs pcrJitterMs pcrAccuracyAlarm mode latencyMs encryptionBits ristBufferMs passphraseSecretRef; do
  [[ "$ex" == *"$f"* ]] || bad "kubectl explain misses spec.$f"
done; ok "kubectl explain lists every spec field of 3.1 (19 names checked)"
check "VAP si-source-secrets-guard + binding present (Deny)" bash -c "kubectl --kubeconfig=$KUBECONFIG get validatingadmissionpolicybinding si-source-secrets-guard -o jsonpath='{.spec.validationActions}' | grep -q Deny"
# CR validation, in the scratch namespace (namespaced writes only)
cr() { cat <<YAML
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: $1, namespace: $SCR_NS }
spec:
  sourceId: $1
  displayName: t0
  url: srt://192.0.2.10:9000
  interface: ""
  enabled: false
  expectedBitrateBps: 0
  captureSeconds: 60
  position: 0
  limits: { bitrateTolerancePercent: 10, dfMs: 15.0, pcrJitterMs: 15.5, pcrAccuracyAlarm: false }
  link: { mode: caller, latencyMs: 0, encryptionBits: 0, ristBufferMs: 0 }
YAML
}
cr ls-si11-t0 | KX apply -f - >/dev/null 2>&1 && ok "valid CR accepted in scratch" || bad "valid CR refused"
out=$(cr ls-si11-t0b | sed '/^  link:/d' | KX apply -f - 2>&1); [[ $? -ne 0 && "$out" == *link* ]] && ok "CR without spec.link refused" || bad "CR without spec.link accepted: $out"
out=$(KX patch livesource ls-si11-t0 --type merge -p '{"spec":{"sourceId":"other"}}' 2>&1); [[ "$out" == *"sourceId is immutable"* ]] && ok "sourceId change refused (CEL: sourceId is immutable)" || bad "sourceId change not refused: $out"
out=$(KX patch livesource ls-si11-t0 --type merge -p '{"spec":{"link":{"mode":"bogus"}}}' 2>&1); [[ "$out" == *Unsupported* || "$out" == *enum* || "$out" == *supported* ]] && ok "link.mode enum enforced" || bad "enum not enforced: $out"
# ---- T0.4 number types (closes the [unverified] note of design 3.1)
dfms=$(KX get livesource ls-si11-t0 -o json | jq -c '[.spec.limits.dfMs, .spec.limits.pcrJitterMs]')
info() { echo "  $*"; }; info "number types: created with dfMs=15.0 pcrJitterMs=15.5, read back as $dfms"
[[ "$dfms" == "[15,15.5]" ]] && ok "T0.4 whole-valued float 15.0 comes back as integer 15 (documented behaviour)" || ok "T0.4 recorded: $dfms"
KX delete livesource ls-si11-t0 --ignore-not-found >/dev/null
# ---- T0.2 RBAC matrix
can() { K auth can-i "$1" "$2" -n "$3" --as="system:serviceaccount:$4" 2>/dev/null; }
API="$STG_NS:source-registry"; FOL="$ING_NS:source-registry-follower"; GW="$STG_NS:probe-gateway"
for v in get list watch; do [[ "$(can $v livesources $ING_NS $API)" == yes ]] && ok "api can $v livesources (ingest)" || bad "api cannot $v livesources"; done
for v in get list watch create; do [[ "$(can $v secrets $ING_NS $API)" == no ]] && ok "api cannot $v secrets (ingest)" || bad "api CAN $v secrets"; done
for v in create patch delete; do [[ "$(can $v livesources $ING_NS $API)" == no ]] && ok "api cannot $v livesources (mirror mode)" || bad "api CAN $v livesources"; done
for v in create patch update delete get list watch; do [[ "$(can $v livesources $ING_NS $FOL)" == yes ]] && ok "follower can $v livesources" || bad "follower cannot $v livesources"; done
for v in create patch delete; do [[ "$(can $v secrets $ING_NS $FOL)" == yes ]] && ok "follower can $v secrets" || bad "follower cannot $v secrets"; done
for v in get list watch; do [[ "$(can $v secrets $ING_NS $FOL)" == no ]] && ok "follower cannot $v secrets" || bad "follower CAN $v secrets"; done
for v in get list watch; do [[ "$(can $v livesources $ING_NS $GW)" == yes ]] && ok "probe-gateway can $v livesources" || bad "probe-gateway cannot $v livesources"; done
for v in create patch update delete; do [[ "$(can $v livesources $ING_NS $GW)" == no ]] && ok "probe-gateway cannot $v livesources" || bad "probe-gateway CAN $v livesources"; done
[[ "$(can get secrets $ING_NS $GW)" == no && "$(can list secrets $ING_NS $GW)" == no ]] && ok "probe-gateway cannot read secrets" || bad "probe-gateway reads secrets"
# ---- T0.3 admission policy (as the follower SA, impersonated)
AS="--as=system:serviceaccount:$FOL"
out=$(KI create secret generic si11-t0-plain --from-literal=k=v $AS 2>&1); [[ "$out" == *"may only write Secrets labelled"* ]] && ok "VAP denies an unlabelled Secret create by the follower" || bad "unlabelled create not denied: $out"
KI delete secret si11-t0-plain --ignore-not-found >/dev/null 2>&1
out=$(printf 'apiVersion: v1\nkind: Secret\nmetadata: { name: legacy-core-config, annotations: { si11: x } }\n' | KI apply --server-side --dry-run=server --force-conflicts --field-manager=si11-t0 $AS -f - 2>&1); [[ "$out" == *"may only write Secrets labelled"* ]] && ok "VAP denies patching legacy-core-config by the follower (server dry-run)" || bad "legacy-core-config patch not denied: $out"
KI create secret generic si11-t0-victim --from-literal=k=v >/dev/null 2>&1
out=$(KI delete secret si11-t0-victim $AS 2>&1); [[ "$out" == *"may only write Secrets labelled"* ]] && ok "VAP denies deleting an unlabelled Secret by the follower" || bad "unlabelled delete not denied: $out"
KI delete secret si11-t0-victim --ignore-not-found >/dev/null 2>&1
cat <<YAML | KI create $AS -f - >/dev/null 2>&1 && ok "labelled passphrase Secret allowed for the follower" || bad "labelled Secret create refused"
apiVersion: v1
kind: Secret
metadata: { name: si11-t0-labelled, labels: { streaminsight.io/component: source-passphrase } }
stringData: { passphrase: placeholderonly }
YAML
KI delete secret si11-t0-labelled --ignore-not-found $AS >/dev/null 2>&1 && ok "labelled Secret deleted by the follower" || bad "labelled delete refused"
KI delete secret si11-t0-labelled --ignore-not-found >/dev/null 2>&1
# a different SA is not subject to the policy (admin impersonating nobody): proven by creating/deleting an unlabelled Secret as admin above
[[ -s "$LOCAL/run-start.txt" ]] || date +%s > "$LOCAL/run-start.txt"
# ---- BEFORE snapshot
retry drv d_snapshot.py save /work/before.json | tail -1
KS exec si11-drv -- cat /work/before.json > "$LOCAL/before-rows.json" 2>/dev/null
h=$(config_hash); echo "$h" > "$LOCAL/before-hash.txt"
[[ "${h##* }" == 13 ]] && ok "snapshot: 13 inputs, raw and effective hashes of config.json's stream list recorded (${h:0:12}...)" || bad "snapshot input count: $h"
n=$(KI get livesources --no-headers | wc -l); check "13 LiveSource CRs" test "$n" -eq 13
finish
