#!/usr/bin/env bash
# Final state: untouched things stay untouched; no leftovers. Read-only.
source "$(dirname "$0")/common.sh"
rv() { HELM -n "$1" history "$2" -o json | jq -r 'map(select(.status=="deployed"))|.[-1].revision'; }
[[ "$(rv $ING_NS legacy-bridge)" == 5 ]] && ok "alarm legacy-bridge release rev 5 (untouched)" || bad "alarm legacy-bridge rev $(rv $ING_NS legacy-bridge)"
[[ "$(rv $STG_NS alarm-service)" == 13 ]] && ok "alarm-service release rev 13 (untouched)" || bad "alarm-service rev $(rv $STG_NS alarm-service)"
[[ "$(HELM -n $STG_NS get values $SC_REL -o json | jq -r '.route.enabled')" == false ]] && ok "scte35-service route.enabled=false" || bad "route enabled"
[[ -z "$(K get httproute -A -o json | jq -r '.items[]|select(.metadata.name|test("scte35"))|.metadata.name')" ]] && ok "no scte35 HTTPRoute" || bad "scte35 HTTPRoute exists"
lc=$(KI get pods -l app.kubernetes.io/name=legacy-core -o jsonpath='{.items[0].status.containerStatuses[0].restartCount} {.items[0].metadata.name}'); echo "  legacy-core: $lc"; [[ "${lc%% *}" == 0 ]] && ok "legacy-core 0 restarts, same pod" || bad "legacy-core restarted"
KS get pods,svc,cm,pvc,networkpolicy -l app.kubernetes.io/name=$SCR --no-headers 2>/dev/null | wc -l | grep -q '^ *0$' && ok "no scratch objects left in $STG_NS" || bad "scratch objects left in $STG_NS"
KI get pods,svc,cm -l app.kubernetes.io/name=$SCR --no-headers 2>/dev/null | wc -l | grep -q '^ *0$' && ok "no scratch objects left in $ING_NS" || bad "scratch objects left in $ING_NS"
echo "  soak: $(KS get cronjob cycle8-soak --no-headers 2>/dev/null)"
echo "  schemas: $(KS exec si8-drv -- python -c "import os,psycopg;c=psycopg.connect(os.environ['SC_DB_URL']);print([r[0] for r in c.execute(\"select schema_name from information_schema.schemata where schema_name in ('scscratch')\").fetchall()])" 2>/dev/null)"
finish
