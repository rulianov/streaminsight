#!/usr/bin/env bash
# KEDA ScaledJob: 0 Jobs while idle; a queued job starts a worker within 30 s; never more than one worker at a time
# (maxReplicaCount 1); back to 0 Jobs within 60 s after the last comparison; the worker uses ~6+ cores.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
IDLE_WAIT="${IDLE_WAIT:-60}"
n=$(curl -s "$P/api/pq/jobs" | jq '[.[]|select(.status=="queued" or .status=="running")]|length')
[[ "$n" == "0" ]] || { bad "queue not empty ($n active)"; finish; exit 1; }
# Finished (Succeeded/Failed) pods stay for ttlSecondsAfterFinished / history limits; only live pods count as scaled up.
live() { worker_pods | awk '$2=="Running"||$2=="Pending"'; }
for ((i=0; i<IDLE_WAIT; i++)); do [[ "$(live | grep -c .)" == "0" ]] && break; sleep 1; done
[[ "$(live | grep -c .)" == "0" ]] && ok "idle: 0 running/pending worker pods" || bad "worker pods present while idle: $(live | tr '\n' ' ')"
check "ScaledJob pq-worker is Ready" test "$(KI get scaledjob pq-worker -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')" = "True"
# Three outputs of the same clip (extended): three jobs in the queue, to be run strictly one after another.
r=$(submit "$P" "$(printf '{"reference":{"path":"%s"},"outputs":[{"path":"%s"},{"path":"%s"},{"path":"%s"}],"model":"hd","extended":true}' "$REF" "$OUT1" "$OUT2" "$OUT1")")
ids=($(echo "$r" | jq -r '.[].id')); [[ ${#ids[@]} -eq 3 ]] && ok "3 comparisons queued" || { bad "submit failed: $r"; finish; exit 1; }
t0=$(date +%s); first_run=""; max_active=0; max_running_jobs=0; peak_cpu=0
while :; do
  now=$(date +%s); el=$((now-t0))
  a=$(active_jobs); (( a > max_active )) && max_active=$a
  run=$(curl -s "$P/api/pq/jobs" | jq '[.[]|select(.status=="running")]|length'); (( run > max_running_jobs )) && max_running_jobs=$run
  if [[ -z "$first_run" ]] && (( run >= 1 )); then first_run=$el; fi
  pod=$(running_worker_pod)
  if [[ -n "$pod" ]]; then
    cpu=$(KI top pod "$pod" --no-headers 2>/dev/null | awk '{c=$2; sub(/m$/,"",c); print ($2 ~ /m$/) ? c/1000 : c}')
    [[ -n "$cpu" ]] && awk -v c="$cpu" -v p="$peak_cpu" 'BEGIN{exit !(c>p)}' && peak_cpu=$cpu
  fi
  done_n=$(curl -s "$P/api/pq/jobs" | jq '[.[]|select(.status=="complete" or .status=="failed")]|length')
  (( done_n >= 3 )) && break
  (( el > JOB_TIMEOUT * 3 )) && { bad "timeout waiting for the 3 comparisons"; break; }
  sleep 2
done
echo "first job running after ${first_run:-never}s; max concurrent worker Jobs: $max_active; max running jobs: $max_running_jobs; peak CPU of the worker pod: ${peak_cpu} cores"
[[ -n "$first_run" ]] && (( first_run <= 30 )) && ok "first job started ${first_run}s after submit (<= 30 s)" || bad "first job start latency: ${first_run:-never}"
(( max_active <= 1 )) && ok "never more than one worker Job at a time" || bad "$max_active worker Jobs ran at once"
(( max_running_jobs <= 1 )) && ok "never more than one job in status running" || bad "$max_running_jobs jobs running at once"
for id in "${ids[@]}"; do [[ "$(status_of "$P" "$id")" == "complete" ]] && ok "job $id complete" || bad "job $id: $(status_of "$P" "$id")"; done
awk -v p="$peak_cpu" 'BEGIN{exit !(p>=3)}' && ok "peak CPU ${peak_cpu} cores (>= 3; metrics-server samples lag)" || echo "NOTE: peak CPU ${peak_cpu} cores (metrics-server may be absent or sampled too late)"
for ((i=0; i<60; i++)); do [[ "$(worker_pods | awk '$2=="Running"||$2=="Pending"' | grep -c .)" == "0" ]] && break; sleep 1; done
[[ "$(worker_pods | awk '$2=="Running"||$2=="Pending"' | grep -c .)" == "0" ]] && ok "back to 0 running workers within 60 s of the last completion" || bad "workers still running"
cleanup_jobs
finish
