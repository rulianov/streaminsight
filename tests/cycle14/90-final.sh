#!/usr/bin/env bash
# Z: L1 + L2 teardown, then the final-state checks of G12 and G13 (G13 after L3 is run again by the main session: 90-final.sh --after-l3).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "stage Z tears the bench down (L1 + L2) and reads the final state"
AFTER_L3=no; [ "${1:-}" = "--after-l3" ] && AFTER_L3=yes
if [ "$AFTER_L3" = no ]; then
  fetch_results
  bash "$CDIR/99-cleanup.sh" --level 12 --execute || bad "cleanup level 1+2 reported a problem"
fi
LEFT_OUT="$(K get pods,deploy,sts,job,cronjob,svc,pvc,cm,livesources.streaminsight.io -A -l streaminsight.io/bench=c14 -o json 2>/dev/null | jq --arg a "$NSB" --arg b "$NSC" '[.items[]|select(.metadata.namespace!=$a and .metadata.namespace!=$b)]|length')"
PODS_NOW="$(K get pods -A --field-selector "spec.nodeName=$NODE" -o json | jq '[.items[]|select(.status.phase!="Succeeded" and .status.phase!="Failed")]|length')"
# every database query below is READ-ONLY (pg_ro in common.sh: read-only session on the CURRENT CNPG primary; nothing is written, no Secret is read)
SCHEMAS_LEFT="$(for db in metrics alarms health; do pg_ro "$db" "select nspname from pg_namespace where nspname like 'c14bench_%' or nspname='hs14scratch'"; done | sort -u | jq -R . | jq -s .)"
NATS_GONE=true; K -n "$NSB" get deploy c14-nats >/dev/null 2>&1 && NATS_GONE=false
FREE="$(node_sh "df -BG --output=avail / | tail -1 | tr -dc 0-9" 2>/dev/null || echo 0)"
MEMAV="$(node_sh "awk '/MemAvailable/ {printf \"%.2f\", \$2/1048576}' /proc/meminfo" 2>/dev/null)"
# G13 deltas against the G0 baseline: a figure that cannot be computed is left OUT (the gate then FAILs "not measured"), never written as 0
DELTAS="$(jq -n --arg m1 "${MEMAV:-}" --arg f1 "${FREE:-}" --arg m0 "$(g0 '.mem_available_gib//empty')" --arg f0 "$(g0 '.rootfs_free_gb//empty')" \
  '(if $m1 != "" and $m0 != "" then {mem_available_delta_gib:(($m1|tonumber)-($m0|tonumber))} else {} end) + (if $f1 != "" and $f0 != "" and ($f1|tonumber) > 0 then {rootfs_delta_gb:(($f1|tonumber)-($f0|tonumber))} else {} end)')"
[ -n "$DELTAS" ] || DELTAS='{}'
# after L3: what is still there (a list, empty only when really nothing is left)
L3LEFT="[]"
if [ "$AFTER_L3" = yes ]; then
  L3LEFT="$( { for n in "$NSB" "$NSC"; do K get ns "$n" >/dev/null 2>&1 && echo "namespace/$n"; done
    K get priorityclass si-bench >/dev/null 2>&1 && echo "priorityclass/si-bench"
    K get crd stages.kwok.x-k8s.io >/dev/null 2>&1 && echo "crd/stages.kwok.x-k8s.io"
    K get clusterrole,clusterrolebinding -l streaminsight.io/bench=c14 -o name 2>/dev/null
    K get nodes -l streaminsight.io/bench=c14 -o name 2>/dev/null
    node_sh "ip link show si-bench0" >/dev/null 2>&1 && echo "si-bench0"; true; } | jq -R . | jq -s .)"
fi
jq -n --argjson out "${LEFT_OUT:-0}" --argjson schemas "${SCHEMAS_LEFT:-[]}" --argjson nats "$NATS_GONE" --argjson pd "$((PODS_NOW - $(g0 .pods_at_g0)))" --argjson deltas "$DELTAS" --argjson l3left "$L3LEFT" \
  --argjson l3 "$([ $AFTER_L3 = yes ] && echo true || echo false)" --argjson nodes "$(K get nodes --no-headers | wc -l | tr -d ' ')" \
  '{bench_objects_outside_namespaces:$out, schemas_left:$schemas, bench_nats_gone:$nats, pods_delta:$pd, level3_done:$l3, node_count:$nodes, l3_left:$l3left} + $deltas' > "$LOCAL/g13.json"
# G12 measured part (compared with the G0 baseline): restarts/OOMs/evictions of NON-bench pods, shared NATS bytes, c14 ids in the real tables, notifier delivery rows
NB_NOW="$(K get pods -A -o json | jq -c '[.items[]|select((.metadata.labels["streaminsight.io/bench"]//"")!="c14")] | {restarts:([.[].status.containerStatuses[]?.restartCount]|add//0), ooms:([.[].status.containerStatuses[]?|select(.lastState.terminated.reason=="OOMKilled")]|length), evicted:([.[]|select(.status.reason=="Evicted")]|length)}' 2>/dev/null)"
NATS_NOW="$(K get --raw "/api/v1/namespaces/streaminsight-data/services/nats-headless:8222/proxy/jsz" 2>/dev/null | jq '.storage//.store//empty' 2>/dev/null)"
pgq() { pg_ro "$1" "$2"; }
IDS_METRICS="$(pgq metrics "select count(*) from public.sources where source_id like 'c14%'")"; IDS_ALARMS="$(pgq alarms "select count(*) from public.alarms where stream_id like 'c14%'")"
NOTIFY_ROWS="$(pgq "${C14_NOTIFY_DB:-notify}" "select count(*) from deliveries where body like '%c14%' or subject like '%c14%'")"
jq -n --argjson g0 "$(jq -c '.nonbench//null' "$LOCAL/g0.json")" --argjson now "${NB_NOW:-null}" --arg nats0 "$(g0 .shared_nats_store_bytes)" --arg nats1 "${NATS_NOW:-}" \
  --arg idm "$IDS_METRICS" --arg ida "$IDS_ALARMS" --arg nr "$NOTIFY_ROWS" '
  (if $g0 and $now then {non_bench_restarts:($now.restarts-$g0.restarts), non_bench_ooms:($now.ooms-$g0.ooms), non_bench_evictions:($now.evicted-$g0.evicted)} else {} end)
  + (if $nats1 != "" and $nats0 != "null" then {shared_nats_delta_mib:((($nats1|tonumber)-($nats0|tonumber))/1048576)} else {} end)
  + (if $idm != "" and $ida != "" then {c14_ids_in_real_tables:(($idm|tonumber)+($ida|tonumber))} else {} end)
  + (if $nr != "" then {notifier_delivery_rows:($nr|tonumber)} else {} end)
  + {production_contacted:false}' > "$LOCAL/g12-merge.json"
echo "NOTE: real_kv_unexplained_gaps (13 real sources' KV continuity against legacy-core's SRT reconnects) is not computed by any script: the tester adds it to $LOCAL/g12-merge.json (key real_kv_unexplained_gaps) from the guard log and the shared KV history. Keys left out read 'not measured'."
python3 "$CDIR/figures.py" G12 "$LOCAL/c14.jsonl" --merge "$LOCAL/g12-merge.json" > "$LOCAL/g12.json" 2>/dev/null || true
echo "NOTE: mem_available_delta_gib and rootfs_delta_gb come from the G0 baseline (.local/g0.json keys mem_available_gib, rootfs_free_gb; a g0.json written by an older 00-g0 lacks them: G13 then FAILs 'not measured')"
gate G13 "$LOCAL/g13.json"
[ -s "$LOCAL/g12.json" ] && gate G12 "$LOCAL/g12.json" || bad "no .local/g12.json (G12 figures: needs the collector results and the G0 baseline)"
finish
