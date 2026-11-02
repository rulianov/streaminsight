#!/usr/bin/env bash
# Restart and crash recovery: (a) worker SIGTERM re-queues, (b) worker crash re-queued by the reaper (attempts=1) and
# completes, (c) rollout restart of pq-api during a run, (d) three crashes of one job end in `failed`.
# SKIP_CRASH_LOOP=1 skips (d). Crashes are real (kubectl delete --force); only the staleness wait is shortened by
# ageing the job's heartbeat in the database, so (d) takes minutes, not ten.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
start_job() { # prints id; waits until running and mid-way
  local r id; r=$(submit "$P" "$(body_one true)"); id=$(echo "$r" | jq -r '.[0].id'); echo "$id"
}
started_of() { curl -s "$P/api/pq/jobs/$1" | jq -r '.started // 0'; }
job_pod() { db_sql "SELECT worker FROM jobs WHERE id=%s" "$1"; }      # the pod that really owns the job
# A true SIGKILL cannot be sent from here: `kubectl delete --grace-period=0 --force` still gives the container
# SIGTERM (the kubelet waits ~2 s), and the worker then releases the job gracefully (that is case (a)). To exercise the
# reaper we put the database in the state a SIGKILL leaves behind: the row stays `running`, owned by a worker that no
# longer heartbeats (the row is re-labelled so the dying worker cannot release it or heartbeat it), then force-delete.
crash_pod() { # job_id pod
  db_sql "UPDATE jobs SET worker='crashed-' || worker WHERE id=%s AND status='running'" "$1" >/dev/null
  KI delete pod "$2" --grace-period=0 --force >/dev/null 2>&1
}
attempts_of() { db_sql "SELECT attempts FROM jobs WHERE id=%s" "$1"; }

# (a) SIGTERM: pod deletion with the default grace period.
id=$(start_job); wait_status "$P" "$id" running 90 || { bad "(a) not running"; finish; exit 1; }
pod=$(job_pod "$id"); wait_progress "$P" "$id" 0.1 300 >/dev/null || echo "NOTE: (a) job finished early; use a longer CLIP_SECONDS"
s0=$(started_of "$id")
KI delete pod "$pod" --wait=false >/dev/null
requeued=0
for ((i=0; i<15; i++)); do
  st=$(status_of "$P" "$id"); sn=$(started_of "$id")
  if [[ "$st" == "queued" ]] || { [[ "$st" == "running" ]] && [[ "$sn" != "$s0" ]]; }; then requeued=1; break; fi
  sleep 1
done
(( requeued )) && ok "(a) SIGTERM: job re-queued within 15 s (attempts=$(attempts_of "$id"), expected 0)" || bad "(a) job not re-queued within 15 s"
[[ "$(attempts_of "$id")" == "0" ]] && ok "(a) SIGTERM does not count as an attempt" || bad "(a) attempts=$(attempts_of "$id")"
wait_status "$P" "$id" complete && ok "(a) job completed after the restart" || bad "(a) job did not complete"
cleanup_jobs

# (b) crash: worker dies without releasing the job (see crash_pod); the reaper must re-queue it.
id=$(start_job); wait_status "$P" "$id" running 90 || { bad "(b) not running"; finish; exit 1; }
pod=$(job_pod "$id"); sleep 3
crash_pod "$id" "$pod"
limit=$((90 + 30 + 20)); t0=$(date +%s); rq=0
while (( $(date +%s) - t0 < limit )); do
  a=$(attempts_of "$id"); [[ "$a" == "1" ]] && { rq=1; break; }; sleep 3
done
(( rq )) && ok "(b) reaper re-queued the crashed job after $(( $(date +%s) - t0 )) s (attempts=1)" || bad "(b) not re-queued within $limit s"
wait_status "$P" "$id" complete && ok "(b) job completed on a new worker" || bad "(b) job did not complete"
cleanup_jobs

# (c) rolling restart of pq-api during a run: the job list and progress survive.
id=$(start_job); wait_status "$P" "$id" running 90 || { bad "(c) not running"; finish; exit 1; }
before=$(curl -s "$P/api/pq/jobs" | jq -c '[.[].id]')
KI rollout restart deploy/pq-api >/dev/null && KI rollout status deploy/pq-api --timeout=180s >/dev/null && ok "(c) pq-api restarted" || bad "(c) rollout failed"
pq_pf_start
after=$(curl -s "$P/api/pq/jobs" | jq -c '[.[].id]')
[[ "$before" == "$after" ]] && ok "(c) job list unchanged across the restart" || bad "(c) job list changed: $before -> $after"
wait_status "$P" "$id" complete && ok "(c) job completed while the API restarted" || bad "(c) job did not complete"
cleanup_jobs

# (d) three crashes -> failed.
if [[ "${SKIP_CRASH_LOOP:-0}" == "1" ]]; then echo "SKIP: (d) crash loop"; finish; exit $?; fi
id=$(start_job)
for k in 1 2 3; do
  wait_status "$P" "$id" running 120 || { bad "(d) attempt $k: job not running"; break; }
  pod=$(job_pod "$id"); [[ -n "$pod" && "$pod" != None ]] || { bad "(d) attempt $k: no worker pod"; break; }
  sleep 3
  crash_pod "$id" "$pod"
  db_sql "UPDATE jobs SET heartbeat_at = now() - interval '5 minutes' WHERE id=%s AND status='running'" "$id" >/dev/null   # skip the 90 s wait
  for ((i=0; i<90; i++)); do
    st=$(status_of "$P" "$id"); a=$(attempts_of "$id")
    [[ "$st" == "failed" || "$a" == "$k" && "$st" != "running" ]] && break; sleep 2
  done
done
for ((i=0; i<60; i++)); do [[ "$(status_of "$P" "$id")" == "failed" ]] && break; sleep 2; done
doc=$(curl -s "$P/api/pq/jobs/$id")
[[ "$(echo "$doc" | jq -r .status)" == "failed" ]] && ok "(d) job failed after 3 crashes" || bad "(d) status: $(echo "$doc" | jq -r .status)"
[[ "$(echo "$doc" | jq -r .error)" == "the comparison worker stopped unexpectedly 3 times" ]] && ok "(d) error text matches" || bad "(d) error: $(echo "$doc" | jq -r .error)"
cleanup_jobs
finish
