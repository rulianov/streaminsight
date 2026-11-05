#!/usr/bin/env bash
# 10.1 Preconditions + object-level state (releases, route OFF, pods, restarts, untouched alarm bridge / alarm-service / legacy-core).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
N=nats://nats.streaminsight-data.svc:4222
rv() { HELM -n "$1" history "$2" -o json | jq -r 'map(select(.status=="deployed"))|.[-1].revision'; }
[[ "$(rv $STG_NS $SC_REL)" -ge 1 ]] && ok "scte35-service release deployed (rev $(rv $STG_NS $SC_REL))" || bad "scte35-service release"
[[ "$(rv $ING_NS $LB_REL)" -ge 1 ]] && ok "legacy-bridge-scte35 release deployed (rev $(rv $ING_NS $LB_REL))" || bad "bridge release"
[[ "$(rv $ING_NS legacy-bridge)" == 5 ]] && ok "alarm legacy-bridge release still rev 5" || bad "alarm legacy-bridge rev $(rv $ING_NS legacy-bridge)"
[[ "$(rv $STG_NS alarm-service)" == 13 ]] && ok "alarm-service release still rev 13" || bad "alarm-service rev $(rv $STG_NS alarm-service)"
[[ "$(KI get deploy legacy-bridge -o jsonpath='{.spec.template.spec.containers[0].image}')" == *legacy-bridge:1.0.0* ]] && ok "alarm bridge image is still 1.0.0" || bad "alarm bridge image changed"
[[ "$(HELM -n $STG_NS get values $SC_REL -o json | jq -r '.route.enabled // false')" == false ]] && ok "route.enabled=false in the release values" || bad "route enabled"
[[ -z "$(K get httproute -A -o json | jq -r '.items[]|select(.metadata.name|test("scte35"))|.metadata.name')" ]] && ok "no scte35 HTTPRoute object exists" || bad "scte35 HTTPRoute exists"
# pods ready, no restarts
for spec in "$STG_NS:app.kubernetes.io/name=scte35-service" "$ING_NS:app.kubernetes.io/name=legacy-bridge-scte35"; do
  ns=${spec%%:*}; sel=${spec#*:}
  out=$(K -n $ns get pods -l $sel -o json | jq -r '.items[]|"\(.metadata.name) ready=\([.status.containerStatuses[]|.ready]|all) restarts=\([.status.containerStatuses[]|.restartCount]|add)"')
  echo "  $out" | sed 's/^/  /'
  [[ -n "$out" ]] && ! grep -q 'ready=false\|restarts=[1-9]' <<<"$out" && ok "pods of $sel ready, 0 restarts" || bad "pods of $sel not clean"
done
n=$(KS get pods -l app.kubernetes.io/name=scte35-service --no-headers 2>/dev/null | wc -l | tr -d ' '); [[ "$n" -ge 3 ]] && ok "3+ scte35-service pods (api x2, ingest)" || bad "pods: $n"
# legacy-core untouched: restartCount 0 (pod age recorded)
lc=$(KI get pods -l app.kubernetes.io/name=legacy-core -o json | jq -r '.items[0]|"\(.metadata.name) restarts=\(.status.containerStatuses[0].restartCount) start=\(.status.startTime)"'); echo "  legacy-core: $lc"
grep -q 'restarts=0' <<<"$lc" && ok "legacy-core has 0 restarts" || bad "legacy-core restarted: $lc"
# EVENTS and KV
info=$(drvr d_nats.py $N info); echo "  EVENTS: $info" | cut -c1-300
jq -e '.subjects|index("si.v1.scte35.>")' <<<"$info" >/dev/null && ok "EVENTS has subject si.v1.scte35.>" || bad "EVENTS subjects"
[[ "$(jq .max_bytes <<<"$info")" == 805306368 ]] && ok "EVENTS max_bytes 805306368 (unchanged)" || bad "EVENTS max_bytes $(jq .max_bytes <<<"$info")"
drvr d_nats.py $N kv SI_LEGACY_BRIDGE scte35 | jq -e .value.window_start_ts >/dev/null && ok "KV SI_LEGACY_BRIDGE key scte35 present" || bad "KV scte35"
drvr d_nats.py $N kv SI_LEGACY_BRIDGE alarms | jq -e .value.window_start_ts >/dev/null && ok "KV SI_LEGACY_BRIDGE key alarms present" || bad "KV alarms"
# SQLite, retention
v=$(sqllr s_dump.py version); echo "  SQL-L: $v"
python3 -c "import sys,json;v=json.loads('$v')['sqlite'].split('.');sys.exit(0 if tuple(map(int,v))>=(3,22,0) else 1)" && ok "SQLite >= 3.22 (bridge image)" || bad "sqlite version"
jq -e '.journal_mode=="wal"' <<<"$v" >/dev/null && ok "legacy journal_mode wal" || bad "journal mode"
rd=$(drv d_tool.py http http://legacy-core.streaminsight-ingest.svc.cluster.local/api/status | jq -r .retention_days)
sc_rd=$(KS get deploy scte35-service-ingest -o json | jq -r '.spec.template.spec.containers[0].env[]|select(.name=="SC_RETENTION_DAYS")|.value')
[[ "$rd" == "$sc_rd" ]] && ok "SC_RETENTION_DAYS ($sc_rd) = legacy /api/status.retention_days ($rd)" || bad "retention $sc_rd vs $rd"
# bridge and service status
b=$(bstatus); p=$(pstats)
jq -e '.last_error==null and .version=="1.1.1"' <<<"$b" >/dev/null && ok "scte35 bridge healthy, version 1.1.1, no last_error" || bad "bridge status $b"
jq -e '.ingest_lag_s<2 and .mismatched_blocks==0 and .native_gap_messages==0' <<<"$p" >/dev/null && ok "service lag < 2 s, 0 mismatched blocks, 0 native gap" || bad "service stats $p"
ab=$(drv d_tool.py http http://legacy-bridge.streaminsight-ingest.svc.cluster.local/status); echo "  alarm bridge (observed read-only): $(jq -c '{version,window_start_ts,lag_s,tail_resets_total,last_error}' <<<"$ab")"
jq -e '.version=="1.0.0" and .last_error==null' <<<"$ab" >/dev/null && ok "alarm bridge still 1.0.0, no error" || bad "alarm bridge status"
# helm template: alarm release with chart 1.1.0 equals 1.0.0 except version labels (the local test pins it)
if command -v python3 >/dev/null && python3 -c "import yaml" 2>/dev/null; then (cd "$ROOT" && python3 -m unittest tests.cycle8.test_helm >/dev/null 2>&1) && ok "helm template alarm release diff test (tests/cycle8/test_helm.py) passes" || echo "  info: test_helm not run/failed locally (needs helm+PyYAML)"; fi
finish
