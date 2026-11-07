#!/usr/bin/env bash
# G11: canary leak scan (API, pod logs, PostgreSQL dump, NATS `>` capture, Events, ConfigMaps, /metrics) = 0 hits; RBAC: list secrets = no, get other secrets = no, get its own = yes.
source "$(dirname "$0")/common.sh"
c1="https://hooks.slack.com/services/T000/B000/$(openssl rand -hex 12 | tr a-f A-F)"; c2="https://prod-99.westus.logic.azure.com:443/workflows/$(openssl rand -hex 8)/triggers/manual?sig=$(openssl rand -hex 16)"
c3="987654321:AA$(openssl rand -hex 16 | tr a-f A-F)xyz"
needles="$(echo "$c1" "$c2" "$c3" | tr ' ' ',')"
frag1="${c1##*/}"; frag2="${c2##*sig=}"; frag3="${c3#*:}"; needles="$needles,$frag1,$frag2,$frag3"
mock_reset
KC exec si10-drv -- python -c "
import json,urllib.request
base='http://$REL.$SCR.svc/api/notifications'
cur=json.load(urllib.request.urlopen(base))
ch=[{'id':'aaaaaaaa','type':'slack','name':'canary slack','url':'$c1'},{'id':'bbbbbbbb','type':'teams','name':'canary teams','url':'$c2'},
    {'id':'cccccccc','type':'telegram','name':'canary tg','bot_token':'$c3','chat_id':'-100'}]
cfg=dict(cur['settings'],channels=ch,enabled=True)
r=urllib.request.Request(base,json.dumps({'settings':cfg,'revision':cur['revision']}).encode(),{'Content-Type':'application/json'},method='POST')
print(urllib.request.urlopen(r).status)" >/dev/null 2>&1 && ok "canary channels saved" || bad "could not save the canary channels"
drv capture seconds=20 "needles=$needles" > "$LOCAL/g11-capture.log" &
KC exec si10-drv -- python -c "
import json,urllib.request
for ch,t in (('aaaaaaaa','slack'),('bbbbbbbb','teams'),('cccccccc','telegram')):
    r=urllib.request.Request('http://$REL.$SCR.svc/api/notifications/test',json.dumps({'channel':{'id':ch,'type':t,'name':'x'}}).encode(),{'Content-Type':'application/json'},method='POST')
    try: urllib.request.urlopen(r,timeout=15)
    except Exception: pass" >/dev/null 2>&1
wait; cat "$LOCAL/g11-capture.log"; PASS=$((PASS + $(grep -c '^PASS:' "$LOCAL/g11-capture.log"))); FAIL=$((FAIL + $(grep -c '^FAIL:' "$LOCAL/g11-capture.log")))
drv leak-scan "needles=$needles"
n=0; for p in $(pods); do n=$((n + $(KC logs "$p" 2>&1 | grep -cE "$(echo "$needles" | tr ',' '|')"))); done
check "0 canary hits in the pod logs" test "$n" = 0
n=$(K get events -A -o json | grep -cE "$(echo "$needles" | tr ',' '|')" || true); check "0 canary hits in Events" test "${n:-0}" = 0
n=$(K get configmaps -A -o json | grep -cE "$(echo "$needles" | tr ',' '|')" || true); check "0 canary hits in ConfigMaps" test "${n:-0}" = 0
sa="system:serviceaccount:$SCR:$REL"
check "RBAC: cannot list secrets" bash -c "[[ \$(kubectl auth can-i list secrets -n $SCR --as=$sa) == no ]]"
check "RBAC: cannot get other secrets" bash -c "[[ \$(kubectl auth can-i get secret/notify-service-db -n $SCR --as=$sa) == no ]]"
check "RBAC: can get its own webhook secret" bash -c "[[ \$(kubectl auth can-i get secret/si-notify-webhooks-c10 -n $SCR --as=$sa) == yes ]]"
check "RBAC: cannot create secrets" bash -c "[[ \$(kubectl auth can-i create secrets -n $SCR --as=$sa) == no ]]"
check "RBAC: cannot list secrets in the main namespace" bash -c "[[ \$(kubectl auth can-i get secret/si-notify-webhooks -n $STG --as=$sa) == no ]]"
check "the Secret holds the canaries (they are only there)" bash -c "kubectl -n $SCR get secret si-notify-webhooks-c10 -o json | jq -e '.data|length==3'"
finish
