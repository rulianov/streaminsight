#!/usr/bin/env bash
# Remove everything the cycle 2 tests created: si-test-* comparisons on both services, test clips on the data PVC,
# paused/leftover scaling state. Safe to run any time (staging only). KEEP_MEDIA=1 keeps the clips.
source "$(dirname "$0")/common.sh"
unpause_workers
legacy_pf_start && pq_pf_start || { bad "port-forward failed"; finish; exit 1; }
for base in "$L" "$P"; do
  for id in $(curl -s "$base/api/pq/jobs" | jq -r '.[]|select(.reference.name|startswith("si-test-"))|.id'); do
    curl -s -o /dev/null -X DELETE "$base/api/pq/jobs/$id" && echo "deleted $id on $base"
  done
done
if [[ "${KEEP_MEDIA:-0}" != "1" ]]; then
  KI exec deploy/legacy-core -- rm -f "$REF" "$OUT1" "$OUT2" && ok "test clips removed"
fi
left=$(curl -s "$P/api/pq/jobs" | jq '[.[]|select(.reference.name|startswith("si-test-"))]|length'); [[ "$left" == "0" ]] && ok "no si-test jobs left in pq-service" || bad "$left test jobs left"
check "ScaledJob not paused" test -z "$(KI get scaledjob pq-worker -o jsonpath='{.metadata.annotations.autoscaling\.keda\.sh/paused}')"
finish
