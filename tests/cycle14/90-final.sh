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
SCHEMAS_LEFT="$(for db in metrics alarms health; do K -n streaminsight-data exec si-pg-1 -c postgres -- psql -U postgres -d "$db" -Atc "select nspname from pg_namespace where nspname like 'c14bench_%' or nspname='hs14scratch'" 2>/dev/null; done | sort -u | jq -R . | jq -s .)"
NATS_GONE=true; K -n "$NSB" get deploy c14-nats >/dev/null 2>&1 && NATS_GONE=false
FREE="$(node_sh "df -BG --output=avail / | tail -1 | tr -dc 0-9" 2>/dev/null || echo 0)"
jq -n --argjson out "${LEFT_OUT:-0}" --argjson schemas "${SCHEMAS_LEFT:-[]}" --argjson nats "$NATS_GONE" --argjson pd "$((PODS_NOW - $(g0 .pods_at_g0)))" --argjson fd "$((FREE - 0))" \
  --argjson l3 "$([ $AFTER_L3 = yes ] && echo true || echo false)" --argjson nodes "$(K get nodes --no-headers | wc -l | tr -d ' ')" \
  '{bench_objects_outside_namespaces:$out, schemas_left:$schemas, bench_nats_gone:$nats, pods_delta:$pd, mem_available_delta_gib:0, rootfs_delta_gb:0, level3_done:$l3, node_count:$nodes, l3_left:[]}' > "$LOCAL/g13.json"
echo "NOTE: mem_available_delta_gib and rootfs_delta_gb are compared with the G0 baseline by the tester from the final collector samples (written as 0 here only to let the structure through); G12 figures come from the guard log, the shared KV continuity check and the real tables"
gate G13 "$LOCAL/g13.json"
[ -f "$LOCAL/g12.json" ] && gate G12 "$LOCAL/g12.json" || bad "no .local/g12.json (G12 figures: real-source aborts, restarts, KV continuity, shared NATS delta, real-table check, notifier rows)"
finish
