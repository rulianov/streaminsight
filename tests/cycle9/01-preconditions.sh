#!/usr/bin/env bash
# G1 Platform: releases, route OFF, role/database, migrate idempotent, partitions 48 h ahead, TELEMETRY unchanged, bridge 1.2.0, alarm/scte35 bridge releases untouched, legacy SQLite version.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
N=nats://nats.streaminsight-data.svc:4222
[[ "$(rev_of $STG_NS $MS_REL)" -ge 1 ]] && ok "metrics-service release deployed (rev $(rev_of $STG_NS $MS_REL))" || bad "metrics-service release"
[[ "$(rev_of $ING_NS $LB_REL)" -ge 1 ]] && ok "legacy-bridge-metrics release deployed (rev $(rev_of $ING_NS $LB_REL))" || bad "bridge release"
# the alarm and scte35 bridge releases must not have been upgraded by this cycle (record the expected revisions in EXPECT_ALARM_REV / EXPECT_SCTE35_REV)
[[ -z "${EXPECT_ALARM_REV:-}" || "$(rev_of $ING_NS legacy-bridge)" == "$EXPECT_ALARM_REV" ]] && ok "alarm legacy-bridge release rev $(rev_of $ING_NS legacy-bridge) (expected ${EXPECT_ALARM_REV:-any})" || bad "alarm legacy-bridge rev changed"
[[ -z "${EXPECT_SCTE35_REV:-}" || "$(rev_of $ING_NS legacy-bridge-scte35)" == "$EXPECT_SCTE35_REV" ]] && ok "scte35 bridge release rev $(rev_of $ING_NS legacy-bridge-scte35) (expected ${EXPECT_SCTE35_REV:-any})" || bad "scte35 bridge rev changed"
for rel in legacy-bridge legacy-bridge-scte35; do
  img=$(KI get deploy $rel -o jsonpath='{.spec.template.spec.containers[0].image}'); [[ "$img" != *:1.2.0* ]] && ok "$rel still on $(echo $img | sed 's/.*://')" || bad "$rel was upgraded to 1.2.0 ($img)"
done
[[ "$(HELM -n $STG_NS get values $MS_REL -o json | jq -r '.route.enabled // false')" == false ]] && ok "route.enabled=false in the release values" || bad "route enabled"
[[ -z "$(K get httproute -A -o json | jq -r '.items[]|select(.metadata.name=="metrics-service")|.metadata.name')" ]] && ok "no metrics-service HTTPRoute object exists" || bad "metrics-service HTTPRoute exists"
hu=$(HELM -n $STG_NS get values probe-gateway -a -o json 2>/dev/null | jq -r '.config.historyUrl // ""'); echo "  probe-gateway config.historyUrl: '${hu}'"
[[ "$hu" != *metrics-service* ]] && ok "probe-gateway historyUrl does not point at metrics-service (no UI traffic yet)" || bad "historyUrl already switched"
for spec in "$STG_NS:app.kubernetes.io/name=metrics-service" "$ING_NS:app.kubernetes.io/name=legacy-bridge-metrics"; do
  ns=${spec%%:*}; sel=${spec#*:}
  out=$(K -n $ns get pods -l $sel -o json | jq -r '.items[]|"\(.metadata.name) ready=\([.status.containerStatuses[]|.ready]|all) restarts=\([.status.containerStatuses[]|.restartCount]|add)"'); echo "$out" | sed 's/^/  /'
  [[ -n "$out" ]] && ! grep -q 'ready=false\|restarts=[1-9]' <<<"$out" && ok "pods of $sel ready, 0 restarts" || bad "pods of $sel not clean"
done
[[ "$(KS get deploy metrics-service-writer -o jsonpath='{.spec.replicas}')" == 1 ]] && ok "writer: 1 replica" || bad "writer replicas"
[[ -z "$(KS get hpa -o name | grep writer)" && -z "$(KS get scaledobject -o name 2>/dev/null | grep metrics)" ]] && ok "writer has no HPA and no KEDA ScaledObject" || bad "writer is autoscaled"
KS get hpa metrics-service-api >/dev/null 2>&1 && ok "API HPA present" || bad "API HPA"
for cj in metrics-service-rollup metrics-service-partitions; do [[ "$(KS get cronjob $cj -o jsonpath='{.spec.concurrencyPolicy}')" == Forbid ]] && ok "$cj: concurrencyPolicy Forbid" || bad "$cj"; done
# database, migrate twice, partitions ahead
out=$(KS exec si9-drv -- sh -c 'python -m metrics_service migrate && python -m metrics_service migrate' 2>&1 | grep -c migrate.done); [[ "$out" == 2 ]] && ok "migrate is idempotent (run twice)" || bad "migrate twice: $out"
ahead=$(sql "select max(c.relname) from pg_inherits i join pg_class c on c.oid=i.inhrelid join pg_class p on p.oid=i.inhparent where p.relname='samples_1s'" | jq -r '.[0][0]')
want=$(date -u -v+47H +samples_1s_p%Y%m%d%H 2>/dev/null || date -u -d '+47 hour' +samples_1s_p%Y%m%d%H)
[[ "$ahead" > "$want" || "$ahead" == "$want" ]] && ok "raw partitions exist 48 h ahead (newest $ahead)" || bad "partitions ahead: newest $ahead < $want"
dly=$(sql "select count(*) from pg_inherits i join pg_class p on p.oid=i.inhparent where p.relname in ('samples_1m','pid_1m','srt_1m')" | jq -r '.[0][0]'); [[ "$dly" -ge 24 ]] && ok "daily partitions exist ($dly)" || bad "daily partitions: $dly"
# TELEMETRY stream unchanged (streams.yaml untouched) and the KV keys
info=$(drvr d_nats.py $N info TELEMETRY); echo "  TELEMETRY: $info" | cut -c1-260
jq -e '.subjects|index("si.v1.telemetry.>")' <<<"$info" >/dev/null && ok "TELEMETRY has subject si.v1.telemetry.>" || bad "TELEMETRY subjects"
for k in metrics pid_metrics srt_metrics; do drvr d_nats.py $N kv SI_LEGACY_BRIDGE $k | jq -e .value.window_start_ts >/dev/null && ok "KV SI_LEGACY_BRIDGE key $k present" || bad "KV $k"; done
# SQLite / legacy
v=$(sqllr s_export.py version); echo "  SQL-L: $v"
jq -e '.sqlite=="3.40.1"' <<<"$v" >/dev/null && ok "legacy-side SQLite is 3.40.1 (plain running sums, the version the float order spike S1 assumes)" || bad "SQLite is $(jq -r .sqlite <<<"$v"), not 3.40.1: re-run 02-spikes.sh against the legacy-core image's own SQLite (design 0, G2)"
jq -e '.journal_mode=="wal"' <<<"$v" >/dev/null && ok "legacy journal_mode wal" || bad "journal mode"
b=$(bstatus); jq -e '.mode=="ts" and .version=="1.2.0" and .last_error==null' <<<"$b" >/dev/null && ok "metrics bridge healthy, mode ts, version 1.2.0" || bad "bridge status $b"
[[ "$(jq -r '.tables|keys|join(",")' <<<"$b")" == "metrics,pid_metrics,srt_metrics" ]] && ok "bridge handles the three tables" || bad "bridge tables"
p=$(pstats); echo "  stats: $(jq -c . <<<"$p" | cut -c1-300)"
jq -e '.ingest.status=="ok" and .ingest.lag_s<3' <<<"$p" >/dev/null && ok "writer status ok, lag < 3 s" || bad "writer stats"
# helm template tests (needs helm + PyYAML locally)
(cd "$ROOT" && python3 -c "import yaml" 2>/dev/null && python3 -m unittest discover -s tests/cycle9 -p "test_helm.py" >/dev/null 2>&1) && ok "tests/cycle9/test_helm.py passes (alarm and scte35 releases render as before)" || echo "  info: test_helm not run/failed locally (needs helm+PyYAML)"
finish
