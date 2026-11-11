#!/usr/bin/env bash
# G10: the hard PostgreSQL caps of alarm-service 1.1.0 and metrics-service 1.1.0 on SCRATCH releases in si-c14-bench (A1 + A6 for the scratch schemas), 1,000 requests at 40 concurrent
# per release (cycle 10 G13 pattern), per-pod connections by application_name read from the server (pg_stat_activity) every 0.5 s by `si_loadgen pgcaps` INSIDE the collector pod.
# Both releases are rendered, labelled (scratch/label.py) and applied like stage C4's c14-hs (scratch_release in common.sh): every object carries streaminsight.io/bench=c14, bench-role
# workload, c14-pg rw, priorityClass si-bench, so teardown L1/L2 covers Deployments, Jobs and CronJobs and the migrate Jobs reach PostgreSQL under the bench NetworkPolicy.
# The scratch alarm ingest is pointed at the BENCH NATS (never the shared one). The database Secrets are named by the environment and never read here:
#   C14_ALARM_DB_SECRET, C14_METRICS_DB_SECRET (scratch roles with CREATE on c14bench_alarms / c14bench_metrics), C14_PG_MONITOR_SECRET (a read-only pg_monitor role URI, key `uri`:
#   the collector pod exposes it as C14_PG_URL: the bench's own monitoring path), C14_TAG_ALARM, C14_TAG_METRICS, C14_ECR_REGISTRY.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A6
: "${C14_ALARM_DB_SECRET:?}" "${C14_METRICS_DB_SECRET:?}" "${C14_TAG_ALARM:?}" "${C14_TAG_METRICS:?}" "${C14_PG_MONITOR_SECRET:?name of the Secret (key uri) with the read-only monitoring role URI, created by the main session, never read here}"
[ -n "$ECR_REGISTRY" ] || { echo "set C14_ECR_REGISTRY" >&2; exit 2; }
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
echo "== chart guard: a worst case above the role budget must refuse to render"
if helm template x "$ROOT/deploy/alarm-service" --set image.repository=r/x --set image.tag=1 --set api.poolMax=4 >/dev/null 2>&1; then bad "alarm-service chart rendered with poolMax 4 (budget exceeded)"; else ok "alarm-service chart refuses poolMax 4"; fi
if helm template x "$ROOT/deploy/metrics-service" --set image.repository=r/x --set image.tag=1 --set api.poolMax=4 >/dev/null 2>&1; then bad "metrics-service chart rendered with poolMax 4"; else ok "metrics-service chart refuses poolMax 4"; fi
NATS="nats://c14-nats.$NSB.svc:4222"
scratch_release c14-alarm "$ROOT/deploy/alarm-service" alarm-service-migrate \
  --set "image.repository=$ECR_REGISTRY/streaminsight/alarm-service" --set "image.tag=$C14_TAG_ALARM" --set database.schema=c14bench_alarms --set "database.secretName=$C14_ALARM_DB_SECRET" \
  --set "config.natsUrl=$NATS" --set config.legacyUrl= --set autoscaling.enabled=false --set api.replicaCount=1 --set api.podDisruptionBudget.enabled=false --set route.enabled=false \
  && ok "scratch alarm-service applied (labelled, bench NATS)" || { bad "scratch alarm-service (render, label, migrate, apply)"; finish; exit 1; }
scratch_release c14-metrics "$ROOT/deploy/metrics-service" metrics-service-migrate \
  --set "image.repository=$ECR_REGISTRY/streaminsight/metrics-service" --set "image.tag=$C14_TAG_METRICS" --set database.schema=c14bench_metrics --set "database.secretName=$C14_METRICS_DB_SECRET" \
  --set "config.natsUrl=$NATS" --set config.legacyUrl= --set config.probeUrl= --set autoscaling.enabled=false --set api.replicaCount=1 --set api.podDisruptionBudget.enabled=false \
  --set rollup.enabled=false --set partitions.enabled=false --set route.enabled=false \
  && ok "scratch metrics-service applied (labelled, bench NATS)" || { bad "scratch metrics-service (render, label, migrate, apply)"; finish; exit 1; }
SYNTH_ON=0; CLEANED=0
cleanup() {      # idempotent; runs on every exit path (early exit, INT, TERM, normal end) and never changes the exit code
  local rc=$?
  trap - EXIT INT TERM
  if [ "$CLEANED" = 0 ]; then
    CLEANED=1
    if [ "$SYNTH_ON" = 1 ]; then
      helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set synth.enabled=false >/dev/null 2>&1 || echo "could not switch the synth off (helm upgrade)" >&2
      KB scale deploy alarm-service-api alarm-service-ingest metrics-service-api metrics-service-writer --replicas=0 >/dev/null 2>&1 || true
    fi
  fi
  return $rc
}
trap 'cleanup; exit $?' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# the collector scrapes the scratch writer's /metrics (lag histogram) through c14-ms-writer; the synth (about 200 sources, a modest writer feed) runs for the whole burst so metrics_writer_lag_seconds moves (G10 needs it measured); it also needs the monitoring role URI as C14_PG_URL
SYNTH_ON=1
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set scratchMetricsWriter.enabled=true --set scratchMetricsWriter.release=c14-metrics \
  --set "collector.pgMonitorSecret=$C14_PG_MONITOR_SECRET" --set synth.enabled=true --set "synth.sources=${C14_G10_SYNTH_SOURCES:-200}" --set "synth.seconds=${C14_G10_SYNTH_SECONDS:-1500}" >/dev/null || { bad "helm upgrade (collector monitoring secret, writer Service)"; finish; exit 1; }
KB rollout status deploy/c14-collector --timeout=180s >/dev/null 2>&1 || { bad "collector did not roll out"; finish; exit 1; }
for d in alarm-service-api metrics-service-api metrics-service-writer; do KB rollout status "deploy/$d" --timeout=240s >/dev/null 2>&1 && ok "$d ready" || { bad "$d not ready"; finish; exit 1; }; done
echo "load: si_loadgen pgcaps INSIDE the collector pod (no workstation loop; about 5 min per release including the 150 s idle wait)"
rm -f "$LOCAL/g10.json" "$LOCAL/g10-merge.json"        # never evaluate a figures file from an earlier run
T0="$(date +%s)"
AL="$(KB exec deploy/c14-collector -- python -m si_loadgen pgcaps --url "http://alarm-service-api.$NSB.svc:80" --paths "/api/alarms/facets,/v1/alarms/stats,/readyz,/api/alarms/summary" \
  --app-like 'alarm-service-api%' --cap 3 --pool-timeout 5 --requests 1000 --concurrency 40 --pods 1 2>/dev/null | tail -1)"
MS="$(KB exec deploy/c14-collector -- python -m si_loadgen pgcaps --url "http://metrics-service-api.$NSB.svc:80" --paths "/readyz,/v1/metrics/stats,/api/metrics" \
  --app-like 'metrics-service-api%' --cap 3 --pool-timeout 5 --requests 1000 --concurrency 40 --pods 1 2>/dev/null | tail -1)"
T1="$(date +%s)"
if jq -e . >/dev/null 2>&1 <<<"$AL" && jq -e . >/dev/null 2>&1 <<<"$MS"; then
  jq -n --argjson a "$AL" --argjson m "$MS" --argjson t0 "$T0" --argjson t1 "$T1" \
    '{releases:{"alarm-service":($a|del(.server_total_peak)), "metrics-service":($m|del(.server_total_peak))}, server_total_peak:([$a.server_total_peak, $m.server_total_peak]|map(select(.!=null))|max), window:[$t0,$t1]}' > "$LOCAL/g10-merge.json"
  ok "pgcaps figures written ($LOCAL/g10-merge.json)"
else
  rm -f "$LOCAL/g10-merge.json"; bad "pgcaps produced no figures (kubectl -n $NSB logs deploy/c14-collector; is C14_PG_URL set from $C14_PG_MONITOR_SECRET?)"
fi
fetch_results
if [ -f "$LOCAL/g10-merge.json" ]; then
  python3 "$CDIR/figures.py" G10 "$LOCAL/c14.jsonl" --merge "$LOCAL/g10-merge.json" > "$LOCAL/g10.json" 2>/dev/null && {
    jq -e '.writer_lag_during_burst_s != null' "$LOCAL/g10.json" >/dev/null 2>&1 || bad "G10 writer lag not measured (no metrics_writer_lag_seconds observations during the burst: is the synth feeding the scratch writer?)"
    gate G10 "$LOCAL/g10.json"; } || bad "no G10 figures (collector results missing)"
fi
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set synth.enabled=false >/dev/null 2>&1 || bad "could not switch the synth off (helm upgrade)"
KB scale deploy alarm-service-api alarm-service-ingest metrics-service-api metrics-service-writer --replicas=0 >/dev/null 2>&1
CLEANED=1
finish
