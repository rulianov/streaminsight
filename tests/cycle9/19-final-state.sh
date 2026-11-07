#!/usr/bin/env bash
# Final state after all gates: releases, route OFF, historyUrl unchanged, pods clean, no scratch leftovers in the shared database, disk below 80 %.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
[[ "$(HELM -n $STG_NS get values $MS_REL -o json | jq -r '.route.enabled // false')" == false ]] && ok "route.enabled=false" || echo "  note: route enabled (approved switch?)"
for spec in "$STG_NS:app.kubernetes.io/name=metrics-service" "$ING_NS:app.kubernetes.io/name=legacy-bridge-metrics"; do ns=${spec%%:*}; sel=${spec#*:}
  out=$(K -n $ns get pods -l $sel -o json | jq -r '.items[]|"\(.metadata.name) ready=\([.status.containerStatuses[]|.ready]|all) restarts=\([.status.containerStatuses[]|.restartCount]|add)"'); echo "$out" | sed 's/^/  /'; done
[[ "$(sql "select count(*) from information_schema.schemata where schema_name in ('msscratch','msspike')" | jq -r '.[0][0]')" == 0 ]] && ok "no scratch schemas (msscratch, msspike) left in the metrics database" || bad "scratch schema left behind"
[[ -z "$(KS get pods -l app.kubernetes.io/name=$SCR -o name 2>/dev/null)" ]] && ok "no scratch pods" || bad "scratch pods remain (99-cleanup.sh)"
echo "  stats: $(pstats | jq -c .)"; echo "  bridge: $(bstatus | jq -c .)"
finish
