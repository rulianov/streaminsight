#!/usr/bin/env bash
# G10: the hard PostgreSQL caps of alarm-service 1.1.0 and metrics-service 1.1.0 on SCRATCH releases in si-c14-bench (A1 + A6 for the scratch schemas), 1,000 requests at 40 concurrent
# per release (cycle 10 G13 pattern), per-pod connections by application_name read from the server (pg_stat_activity) every 0.5 s.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A6
: "${C14_ALARM_DB_SECRET:?}" "${C14_METRICS_DB_SECRET:?}" "${C14_TAG_ALARM:?}" "${C14_TAG_METRICS:?}"
echo "== chart guard: a worst case above the role budget must refuse to render"
if helm template x "$ROOT/deploy/alarm-service" --set image.repository=r/x --set image.tag=1 --set api.poolMax=4 >/dev/null 2>&1; then bad "alarm-service chart rendered with poolMax 4 (budget exceeded)"; else ok "alarm-service chart refuses poolMax 4"; fi
if helm template x "$ROOT/deploy/metrics-service" --set image.repository=r/x --set image.tag=1 --set api.poolMax=4 >/dev/null 2>&1; then bad "metrics-service chart rendered with poolMax 4"; else ok "metrics-service chart refuses poolMax 4"; fi
for rel in alarm metrics; do
  secret_var="C14_$(echo "$rel" | tr a-z A-Z)_DB_SECRET"; tag_var="C14_TAG_$(echo "$rel" | tr a-z A-Z)"
  helm --kubeconfig="$KUBECONFIG_PATH" upgrade --install "c14-$rel" "$ROOT/deploy/$rel-service" -n "$NSB" \
    --set "image.repository=$ECR_REGISTRY/streaminsight/$rel-service" --set "image.tag=${!tag_var}" --set "database.schema=c14bench_$rel" --set "database.secretName=${!secret_var}" \
    --set autoscaling.enabled=false --set api.replicaCount=1 --set route.enabled=false --set config.legacyUrl= >/dev/null && ok "scratch $rel-service installed" || bad "helm $rel"
done
KB label pods -l 'app.kubernetes.io/name in (alarm-service,metrics-service)' streaminsight.io/bench=c14 streaminsight.io/bench-role=workload c14-pg=rw --overwrite >/dev/null
echo "load: python driver INSIDE the collector pod (no workstation loop); figures to .local/g10.json"
KB exec deploy/c14-collector -- python -m si_loadgen pgcaps >/dev/null 2>&1 || echo "NOTE: the G10 load driver (si_loadgen pgcaps) is not built in 0.1.0: run services/*/tests/test_pool.py logic against the scratch releases with the cycle 10 G13 load script, then fill tests/cycle14/.local/g10.json"
[ -f "$LOCAL/g10.json" ] && gate G10 "$LOCAL/g10.json" || bad "no .local/g10.json (G10 figures missing)"
finish
