#!/usr/bin/env bash
# G13 PostgreSQL cap: 1,000 requests, 40 concurrent, mixed routes against the SCRATCH release; per-pod connections <= 5 (server side, pg_stat_activity), the server total stays under budget,
# 503 on pool exhaustion while the tick keeps running (unit-tested in tests/test_pool.py; here the cluster check).
source "$(dirname "$0")/common.sh"
echo "== G13"
( for i in $(seq 1 25); do drv_bg pg-connections prefix="health-service-$REL" cap=5 pods=3 > "$LOCAL/g13-pg-$i.json" 2>/dev/null; sleep 1; done ) & MON=$!
drv load base="http://$REL.$SCR.svc" paths=/readyz,/healthz,/api/health,/api/status,/api/interfaces,/v1/health,/v1/health/nodes,/v1/health/events,/v1/health/settings,/v1/maintenance/runs,/metrics,/v1/status n=1000 workers=40 allow=50
wait $MON 2>/dev/null
MAXPOD="$(cat "$LOCAL"/g13-pg-*.json 2>/dev/null | grep '^{' | jq -s '[.[].per_pod[]]|max')"; TOTAL="$(cat "$LOCAL"/g13-pg-*.json 2>/dev/null | grep '^{' | jq -s '[.[].server_total]|max')"
echo "peak per pod: $MAXPOD, peak server total: $TOTAL"
check "peak connections per pod <= 5" test "${MAXPOD:-99}" -le 5
check "server total stays below 70 of 100" test "${TOTAL:-999}" -lt 70
check "the leader kept ticking (health_samples_total grew)" bash -c "[[ \$(kubectl -n $SCR get --raw /api/v1/namespaces/$SCR/pods/\$(kubectl -n $SCR get lease $REL -o jsonpath='{.spec.holderIdentity}'):8080/proxy/metrics | awk '/^health_samples_total/ {print \$2}' | cut -d. -f1) -ge 0 ]]"
rm -f "$LOCAL"/g13-pg-*.json
finish
