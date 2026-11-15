#!/usr/bin/env bash
# Stage T (G8, G11): 2,000 x 1 Hz telemetry into the BENCH NATS, a scratch metrics-service 1.1.0 writer on schema c14bench_metrics of the shared PostgreSQL (A6, about 3 GB for under 1 h).
# Precondition: c14bench_metrics.samples_1s must be empty (truncate after G10 or any earlier writer run), otherwise rows_stored includes foreign rows and the G8 lost-rows line misreads.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A6
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
: "${C14_METRICS_DB_SECRET:?name of the Secret with the scratch metrics role URI (created by the main session, never read here)}"
echo "scratch writer: metrics-service 1.1.0, schema c14bench_metrics, NATS = bench NATS (MS_NATS_URL), pool cap 3"
scratch_release c14-metrics "$ROOT/deploy/metrics-service" metrics-service-migrate \
  --set "image.repository=$ECR_REGISTRY/streaminsight/metrics-service" --set "image.tag=${C14_TAG_METRICS:?}" --set database.schema=c14bench_metrics \
  --set "database.secretName=$C14_METRICS_DB_SECRET" --set config.natsUrl="nats://c14-nats.$NSB.svc:4222" --set config.legacyUrl= --set config.probeUrl= \
  --set autoscaling.enabled=false --set api.replicaCount=1 --set api.podDisruptionBudget.enabled=false --set rollup.enabled=false --set partitions.enabled=false --set route.enabled=false \
  && ok "scratch metrics-service applied (every object labelled streaminsight.io/bench=c14, priorityClass si-bench)" || { bad "scratch metrics-service (render, label, migrate, apply)"; finish; exit 1; }
SOURCES=2000; SECONDS_T=2100
T0="$(date +%s)"
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set synth.enabled=true --set "synth.sources=$SOURCES" --set "synth.seconds=$SECONDS_T" \
  --set scratchMetricsWriter.enabled=true --set scratchMetricsWriter.release=c14-metrics >/dev/null || { bad "helm"; finish; exit 1; }
echo "5 min warm + 30 min; the writer lag comes from the scratch writer's /metrics (c14-ms-writer Service, scraped by the collector), the NATS bytes from the bench /jsz"
for ((i=0; i<SECONDS_T+60; i+=30)); do [ "$(guard_state)" = run ] || { bad "guard left run: stopping"; break; }; sleep 30; done
T1="$(date +%s)"
wait_for 300 "synthesizer finished" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get job c14-synth -o json | jq -e '.status.succeeded==1' >/dev/null"
SENT="$(KB logs job/c14-synth 2>/dev/null | tail -1 | jq -r '.sent//empty' 2>/dev/null)"
# rows and relation size from INSIDE the scratch writer pod (its own DB role; the URI is never printed): the schema is the scratch one
MEAS="$(KB exec -i deploy/metrics-service-writer -- python - <<'PY' 2>/dev/null
import json, os, psycopg
c = psycopg.connect(os.environ["MS_DB_URL"])
c.execute("set search_path to c14bench_metrics")
rows = c.execute("select count(*) from samples_1s").fetchone()[0]
size = c.execute("select coalesce(sum(pg_total_relation_size(c.oid)), 0) from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'c14bench_metrics' and c.relkind = 'r' and c.relname like 'samples_1s%'").fetchone()[0]
print(json.dumps({"rows_stored": rows, "samples_1s_bytes": int(size)}))
PY
)"
[ -n "$MEAS" ] || MEAS='{}'
jq -n --argjson t0 "$T0" --argjson t1 "$T1" --argjson src "$SOURCES" --argjson sec "$SECONDS_T" --argjson sent "${SENT:-0}" --argjson m "$MEAS" '{window:[($t0+300),$t1], sources:$src, seconds:$sec} + (if $sent>0 then {sent:$sent} else {} end) + $m' > "$LOCAL/t-merge.json"
fetch_results
python3 "$CDIR/figures.py" G8 "$LOCAL/c14.jsonl" --merge "$LOCAL/t-merge.json" > "$LOCAL/g8.json" 2>/dev/null && gate G8 "$LOCAL/g8.json" || bad "no G8 figures"
python3 "$CDIR/figures.py" G11 "$LOCAL/c14.jsonl" --merge "$LOCAL/t-merge.json" > "$LOCAL/g11.json" 2>/dev/null && gate G11 "$LOCAL/g11.json" || bad "no G11 figures"
finish
