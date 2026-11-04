#!/usr/bin/env bash
# G5: lossless round trip of the PRODUCTION input list through a scratch PRIMARY-mode registry in si-c11-scratch (no legacy involved).
# Production is only read with GET /api/inputs/export (xlsx and xls) into the git-ignored tests/cycle11/.local/ ; passphrases are never exported.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
if [[ ! -s "$LOCAL/prod-inputs.xlsx" || "${REFETCH:-}" == 1 ]]; then
  curl -s -m 30 -X GET "http://192.0.2.159/api/inputs/export?format=xlsx" -o "$LOCAL/prod-inputs.xlsx" && curl -s -m 30 -X GET "http://192.0.2.159/api/inputs/export?format=xls" -o "$LOCAL/prod-inputs.xls"
fi
check "production export files present (read-only GET, 13 inputs)" test -s "$LOCAL/prod-inputs.xlsx" -a -s "$LOCAL/prod-inputs.xls"
KS exec -i si11-drv -- sh -c 'cat > /work/prod.xlsx' < "$LOCAL/prod-inputs.xlsx"; KS exec -i si11-drv -- sh -c 'cat > /work/prod.xls' < "$LOCAL/prod-inputs.xls"
scr_clean_crs
scr_registry_up && ok "scratch primary registry (2 pods, no follower, rbac.write) installed in $SCR_NS" || { bad "scratch registry install"; finish; exit 1; }
sleep 3
ready=$(KX get deploy source-registry-api -o jsonpath='{.status.readyReplicas}'); check "scratch registry pods ready ($ready/2)" test "$ready" = 2
out=$(drv d_g5.py "$R5_URL" A 2>&1); echo "$out" | grep -v "^PASS\|^FAIL" | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
n=$(KX get livesources --no-headers | wc -l); check "kubectl: 13 CRs in $SCR_NS after the production import" test "$n" -eq 13
check "no Secrets (production has no passphrases)" test "$(KX get secrets -l streaminsight.io/component=source-passphrase --no-headers | wc -l)" -eq 0
check "CRs carry the engine annotation (primary writer: probe) and the managed-by label" bash -c "kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources -o json | jq -e '[.items[]|select(.metadata.annotations[\"streaminsight.io/engine\"]==\"probe\" and .metadata.labels[\"app.kubernetes.io/managed-by\"]!=null)]|length==13' >/dev/null"
# phase B: synthetic passphrases (valid characters, canaries)
PPS="C11LEAK$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 26)"; PPR="C11R$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 4)"
echo "$PPS $PPR" > "$LOCAL/g5-canaries.txt"
runphase() { local out; out=$(drv d_g5.py "$R5_URL" "$@" 2>&1); echo "$out" | grep -v "^PASS\|^FAIL" | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'; }
runphase B1 "$PPS" "$PPR"
# Secrets as the admin sees them: one per canary, owner reference set, labelled, no last-applied annotation, value is the canary; resourceVersion stable across a no-op import
sec=$(KX get secrets -l streaminsight.io/component=source-passphrase -o json)
rv1=$(echo "$sec" | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort')
runphase B2 "$PPS" "$PPR"
check "exactly 2 labelled Secrets" test "$(echo "$sec" | jq '.items|length')" -eq 2
check "owner references point at the matching LiveSource uid" bash -c "echo '$(echo "$sec" | jq -c .)' | jq -e --argjson crs \"\$(kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources -o json | jq -c '[.items[]|{name:.metadata.name,uid:.metadata.uid}]')\" '[.items[]|(.metadata.ownerReferences[0]) as \$o|(\$crs|map(select(.name==\$o.name and .uid==\$o.uid))|length)==1 and \$o.name==.metadata.name]|all' >/dev/null"
check "no last-applied-configuration annotation on Secrets or CRs" test "$(echo "$sec" | jq '[.items[]|.metadata.annotations//{}|has("kubectl.kubernetes.io/last-applied-configuration")]|any')" = false -a "$(KX get livesources -o json | jq '[.items[]|.metadata.annotations//{}|has("kubectl.kubernetes.io/last-applied-configuration")]|any')" = false
vals=$(echo "$sec" | jq -r '.items[]|.data.passphrase' | while read -r v; do echo -n "$v" | base64 -d; echo; done | sort | tr '\n' ' ')
check "Secret values are exactly the two canaries" test "$vals" = "$(echo "$PPR $PPS" | tr ' ' '\n' | sort | tr '\n' ' ')"
check "CR spec.url carries no passphrase=/secret= and no canary" bash -c "! kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources -o json --show-managed-fields | grep -q -e 'passphrase=' -e 'secret=' -e '$PPS' -e '$PPR'"
rv1=$(echo "$sec" | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort')
rv2=$(KX get secrets -l streaminsight.io/component=source-passphrase -o json | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort')
check "Secret resourceVersions unchanged by export/import/apply round trips (edit without passphrase included)" test "$rv1" = "$rv2"
runphase B3 "$PPS" "$PPR"
sec3=$(KX get secrets -l streaminsight.io/component=source-passphrase -o json)
check "after clear + set again: two Secrets, values are the canaries" test "$(echo "$sec3" | jq '.items|length')" -eq 2 -a "$(echo "$sec3" | jq -r '.items[]|.data.passphrase' | while read -r v; do echo -n "$v" | base64 -d; echo; done | sort | tr '\n' ' ')" = "$(echo "$PPR $PPS" | tr ' ' '\n' | sort | tr '\n' ' ')"
info() { echo "  $*"; }
info "journal Secret leftover: $(KX get secret source-registry-journal --ignore-not-found -o name)"
check "no journal Secret left behind" test -z "$(KX get secret source-registry-journal --ignore-not-found -o name)"
check "writer Lease exists in scratch" test -n "$(KX get lease source-registry-writer --ignore-not-found -o name)"
finish
