#!/usr/bin/env bash
# G1: metrics-service report aggregates on the cluster: backfill finishes, live cursors follow (lag <= 15 min + 90 s + one CronJob period), the
# rollup CronJob stays within 50 % of its interval (design 7 scaling signal), schema step 2 present. WRITTEN, NOT RUN by the coder.
source "$(dirname "$0")/cluster-common.sh"
echo "== G1 report aggregates"
ensure_driver
wait_for "${BACKFILL_WAIT_S:-3600}" "report backfill done" bash -c "$(declare -f get drv_json KS K); get '$MS_URL/v1/reports/status' | jq -e '.body.backfill.done==true'"
J="$(get "$MS_URL/v1/reports/status")"; echo "$J" | jq -c .body
jqchk "backfill done" "$J" '.body.backfill.done==true'
jqchk "live cursors within 15 min + 90 s + 5 min of now" "$J" '(now - .body.live_cursor_min) < (900 + 90 + 300 + 900)'
JOBS="$(KS get jobs -l app.kubernetes.io/component=rollup -o json)"
echo "$JOBS" | jq -r '.items[]|select(.status.completionTime)|[.metadata.name, ((.status.completionTime|fromdateiso8601) - (.status.startTime|fromdateiso8601))]|@tsv' | tail -5
jqchk "rollup jobs (minute + report) finish within 150 s (50 % of the 5-min schedule)" "$JOBS" \
  '[.items[]|select(.status.completionTime)|((.status.completionTime|fromdateiso8601) - (.status.startTime|fromdateiso8601))]|all(. < 150)'
NOW="$(date +%s)"; FROM=$((NOW - 6 * 3600))
J="$(get "$MS_URL/v1/reports/states?from=$FROM&to=$NOW")"
jqchk "states: every source has intervals reaching now (stored + tail)" "$J" '.status==200 and ([.body.intervals[]|.[-1][1]]|all(. >= '"$NOW"' - 1))'
J="$(get "$MS_URL/v1/reports/aggregates?from=$FROM&to=$NOW")"
jqchk "aggregates: 15-minute rows with state seconds summing to <= 900 each" "$J" '.status==200 and ([.body.buckets[]|(.up_s + .no_signal_s + .unknown_s) <= 900.001]|all)'
finish
