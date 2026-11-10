#!/usr/bin/env bash
# Stage T (G8, G11): 2,000 x 1 Hz telemetry into the BENCH NATS, a scratch metrics-service 1.1.0 writer on schema c14bench_metrics of the shared PostgreSQL (A6, about 3 GB for under 1 h).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A6
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
: "${C14_METRICS_DB_SECRET:?name of the Secret with the scratch metrics role URI (created by the main session, never read here)}"
echo "scratch writer: metrics-service 1.1.0, schema c14bench_metrics, NATS = bench NATS (MS_NATS_URL), pool cap 3"
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --install c14-metrics "$ROOT/deploy/metrics-service" -n "$NSB" \
  --set "image.repository=$ECR_REGISTRY/streaminsight/metrics-service" --set "image.tag=${C14_TAG_METRICS:?}" --set database.schema=c14bench_metrics \
  --set "database.secretName=$C14_METRICS_DB_SECRET" --set config.natsUrl="nats://c14-nats.$NSB.svc:4222" --set config.legacyUrl= --set config.probeUrl= \
  --set autoscaling.enabled=false --set api.replicaCount=1 --set rollup.enabled=false --set partitions.enabled=false --set route.enabled=false \
  --set-string podAnnotations.streaminsight/bench=c14 >/dev/null && ok "scratch metrics-service installed" || { bad "helm"; finish; exit 1; }
KB label pods -l app.kubernetes.io/instance=c14-metrics streaminsight.io/bench=c14 streaminsight.io/bench-role=workload c14-pg=rw --overwrite >/dev/null
helm --kubeconfig="$KUBECONFIG_PATH" upgrade "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set synth.enabled=true >/dev/null
echo "5 min warm + 30 min; the writer lag comes from the scratch writer's /metrics (metrics_writer_lag_seconds)"
sleep 2100
fetch_results
python3 "$CDIR/figures.py" G8 "$LOCAL/c14.jsonl" > "$LOCAL/g8.json" 2>/dev/null && gate G8 "$LOCAL/g8.json"
python3 "$CDIR/figures.py" G11 "$LOCAL/c14.jsonl" > "$LOCAL/g11.json" 2>/dev/null && gate G11 "$LOCAL/g11.json"
finish
