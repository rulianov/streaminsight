#!/usr/bin/env bash
# 8.1 preconditions: pods ready / no restarts, platform objects, SQLite version + WAL, retention, route off, logs clean, bridge window.
source "$(dirname "$0")/common.sh"
tools_up && ok "tools pods (si7-drv, si7-sqll) ready" || { bad "tools pods"; finish; exit 1; }
for d in alarm-service-api alarm-service-ingest; do
  r=$(KS get deploy $d -o jsonpath='{.status.readyReplicas}/{.spec.replicas}'); [[ "${r%/*}" == "${r#*/}" && "${r%/*}" -ge 1 ]] && ok "deploy $d ready $r" || bad "deploy $d $r"
done
[[ "$(KI get deploy legacy-bridge -o jsonpath='{.status.readyReplicas}')" == 1 ]] && ok "deploy legacy-bridge ready" || bad "legacy-bridge not ready"
rs=$( { KS get pods -l app.kubernetes.io/name=alarm-service -o jsonpath='{range .items[*]}{.metadata.name} {.status.containerStatuses[0].restartCount}{"\n"}{end}'; KI get pods -l app.kubernetes.io/name=legacy-bridge -o jsonpath='{range .items[*]}{.metadata.name} {.status.containerStatuses[0].restartCount}{"\n"}{end}'; } )
echo "$rs" | sed 's/^/  restarts: /'
echo "$rs" | awk '$2>0{f=1} END{exit f}' && ok "no container restarts (alarm-service, legacy-bridge)" || bad "restarts present"
info=$(drv d_nats.py nats://nats.streaminsight-data.svc:4222 info)
echo "  EVENTS: $info"
echo "$info" | jq -e '.subjects|index("si.v1.alarm.>")' >/dev/null && ok "EVENTS has subject si.v1.alarm.>" || bad "EVENTS subjects"
[[ "$(echo "$info" | jq .max_bytes)" == 805306368 ]] && ok "EVENTS max_bytes 805306368 (768 MiB)" || bad "EVENTS max_bytes $(echo "$info" | jq .max_bytes)"
kv=$(drv d_nats.py nats://nats.streaminsight-data.svc:4222 kv SI_LEGACY_BRIDGE alarms); echo "  KV state: $kv"
echo "$kv" | jq -e '.value.cursor_id' >/dev/null && ok "KV SI_LEGACY_BRIDGE key alarms holds the cursor state" || bad "KV state"
v=$(sqll s_dump.py version); echo "  SQL-L: $v"
[[ "$(echo "$v" | jq -r .journal_mode)" == wal ]] && ok "legacy database journal_mode wal" || bad "journal_mode"
echo "$v" | jq -e '(.sqlite|split(".")|map(tonumber)) >= [3,22,0]' >/dev/null && ok "sqlite3 $(echo "$v" | jq -r .sqlite) >= 3.22.0 in the bridge image" || bad "sqlite version"
rd=$(drv d_tool.py http "http://legacy-core.streaminsight-ingest.svc/api/status" | jq -r .retention_days)
rda=$(KS get deploy alarm-service-ingest -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="AL_RETENTION_DAYS")].value}')
[[ -n "$rd" && "$rd" == "$rda" ]] && ok "AL_RETENTION_DAYS ($rda) equals legacy /api/status.retention_days ($rd)" || bad "retention: service '$rda' legacy '$rd'"
[[ -z "$(KS get httproute alarm-service -o name 2>/dev/null)" ]] && ok "no HTTPRoute alarm-service (route.enabled=false)" || bad "HTTPRoute exists"
ro=$(KI get deploy legacy-bridge -o jsonpath='{.spec.template.spec.volumes[?(@.name=="legacy-data")].persistentVolumeClaim.readOnly}')
mro=$(KI get deploy legacy-bridge -o jsonpath='{.spec.template.spec.containers[0].volumeMounts[?(@.name=="legacy-data")].readOnly}')
[[ "$ro" == true && "$mro" == true ]] && ok "bridge mounts legacy-core-data readOnly (volume and mount)" || bad "bridge PVC not readOnly ($ro/$mro)"
lc=$(KI get pod -l app.kubernetes.io/name=legacy-core -o jsonpath='{.items[0].status.containerStatuses[0].restartCount} {.items[0].status.startTime}'); echo "  legacy-core pod: restartCount/startTime $lc"
[[ "${lc%% *}" == 0 ]] && ok "legacy-core has not restarted (this suite never restarts it; started ${lc#* })" || bad "legacy-core restartCount ${lc%% *}"
for p in $(KS get pods -l app.kubernetes.io/name=alarm-service -o name) ; do KS logs $p --tail=2000 2>&1; done > "${TMPDIR:-/tmp}/si7-al.log"
KI logs deploy/legacy-bridge --tail=2000 > "${TMPDIR:-/tmp}/si7-lb.log" 2>&1
bl=$(grep -ci '"level": *"\(error\|critical\)"\|Traceback' "${TMPDIR:-/tmp}/si7-al.log" "${TMPDIR:-/tmp}/si7-lb.log" | awk -F: '{s+=$2} END{print s+0}')
[[ "$bl" == 0 ]] && ok "logs clean (no error / Traceback lines in alarm-service and legacy-bridge)" || { bad "$bl error lines in logs"; grep -i '"level": *"\(error\|critical\)"\|Traceback' "${TMPDIR:-/tmp}/si7-al.log" "${TMPDIR:-/tmp}/si7-lb.log" | head -5 | cut -c1-300; }
drv d_tool.py caughtup >/dev/null && ok "bridge cursor current and ingest lag < 2 s" || bad "not caught up"
b=$(bstatus); echo "  bridge: $b"; wst=$(echo "$b" | jq .window_start_ts); echo "  window_start_ts=$wst ($(python3 -c "import time;print(round((time.time()-$wst)/3600,2))") h ago)"
KI get pod -l app.kubernetes.io/name=legacy-bridge -o jsonpath='{.items[0].spec.containers[0].securityContext}' | jq -e '.readOnlyRootFilesystem==true and .capabilities.drop==["ALL"]' >/dev/null && ok "bridge securityContext: read-only root fs, drop ALL" || bad "bridge securityContext"
KI get deploy legacy-bridge -o jsonpath='{.spec.strategy.type}' | grep -q Recreate && ok "bridge strategy Recreate" || bad "bridge strategy"
finish
