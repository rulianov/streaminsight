#!/usr/bin/env bash
# G0 preconditions + the five guards of design section 10, asserted BEFORE any injection. Nothing is injected here.
source "$(dirname "$0")/common.sh"
echo "== G0"
drv events-headroom
check "alarm-service publishRecorded is true" bash -c "kubectl -n $STG get deploy alarm-service-ingest -o json | jq -e '.spec.template.spec.containers[0].env[]|select(.name==\"AL_PUBLISH_RECORDED\")|.value==\"true\"'"
drv kv-info bucket=SOURCE_STATE
check "main release exists, 2 replicas Ready" bash -c "[[ \$(kubectl -n $STG get deploy $MAIN -o jsonpath='{.status.readyReplicas}') == 2 ]]"
echo "== guard 1: only fake secrets in the scratch Secret"
settings channels=aaaaaaaa
drv check-fake-secrets
echo "== guard 2: the scratch release is in test mode with the redirect; the main release is not"
check "scratch NT_TEST_MODE=true with a redirect to the mock" bash -c "kubectl -n $SCR get deploy $REL -o json | jq -e '.spec.template.spec.containers[0].env|(map(select(.name==\"NT_TEST_MODE\"))[0].value==\"true\") and (map(select(.name==\"NT_TEST_REDIRECT\"))[0].value|test(\"mock-webhook\"))'"
check "main release has NO test mode / redirect" bash -c "kubectl -n $STG get deploy $MAIN -o json | jq -e '[.spec.template.spec.containers[0].env[]|select(.name==\"NT_TEST_MODE\" or .name==\"NT_TEST_REDIRECT\")]|length==0'"
echo "== guard 3: scratch NetworkPolicy, negative probe to a public 443 must fail"
check "scratch NetworkPolicy has no 0.0.0.0/0 rule" bash -c "kubectl -n $SCR get networkpolicy $REL -o json | jq -e '[.spec.egress[].to[]?.ipBlock.cidr]|index(\"0.0.0.0/0\")|not'"
p="$(pods | head -1)"
if KC exec "$p" -- python -c "import urllib.request;urllib.request.urlopen('https://example.com',timeout=6)" >/dev/null 2>&1; then bad "negative probe: https://example.com was reachable from the scratch pod"; else ok "negative probe: the scratch pod cannot reach a public 443"; fi
if KS exec "$(KS get pods -l app.kubernetes.io/instance=$MAIN -o name | head -1)" -- python -c "import socket;s=socket.create_connection(('kubernetes.default.svc',443),3)" >/dev/null 2>&1; then ok "main release: kube-apiserver reachable (allowed)"; else bad "main release cannot reach the kube-apiserver (NetworkPolicy too tight?)"; fi
echo "== guard 4: the main release is disabled with 0 channels, its route is OFF"
KS exec "$(KS get pods -l app.kubernetes.io/instance=$MAIN -o name | head -1)" -- python -c "
import json,urllib.request
d=json.load(urllib.request.urlopen('http://localhost:8080/api/notifications'))['settings']
assert d['enabled'] is False and d['channels']==[] and d['rules']==[], d
" >/dev/null 2>&1 && ok "main release: enabled=false, 0 channels, 0 rules" || bad "main release is configured (must stay disabled during the cycle)"
check "no HTTPRoute $MAIN" bash -c "! kubectl -n $STG get httproute $MAIN"
echo "== guard 5: production gets GET requests only (common.sh refuses the production address)"
ok "no production address in use"
finish
