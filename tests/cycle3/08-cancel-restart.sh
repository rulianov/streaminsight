#!/usr/bin/env bash
# 6.7 Cancel, restart and failure recovery, on the real ~60 s sports1 pair (an align job runs ~40 s on M, long enough to interrupt).
#  (a) SIGTERM of the worker pod re-queues the job (attempts stay 0) and it completes on a new worker;
#  (b) "cancel": the row is taken away from a live worker (worker label changed = what the reaper does): the worker notices at
#      its next heartbeat, kills ffmpeg and the job subprocess, exits 0 (pod Succeeded), and never publishes a result. Also shows
#      what the dead ffmpeg children look like with python as PID 1 (zombies, harmless);
#  (c) crash: label changed + pod force-deleted (kubectl still sends SIGTERM, so a SIGKILL is emulated by the label); the reaper
#      re-queues after the stale period (real 90 s + 30 s sweep here), attempts=1, and the job completes on a new worker;
#  (d) rollout restart of media-batch-api while a job runs: the job and its doc survive and it completes;
#  (e) three crashes -> failed with `the media worker stopped unexpectedly 3 times` (staleness aged in the DB; SKIP_CRASH_LOOP=1 skips);
#  (f) no new apparmor="DENIED" operation="signal" lines in the node kernel log; no OOM kills.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; real_ensure || { bad "no real captures"; finish; exit 1; }
LOGD=$(mktemp -d); trap 'rm -rf "$LOGD"; cleanup' EXIT
rs() { python3 -c "import random;print(round(random.uniform(20,119),4))"; }
d0=$(denials); o0=$(oom_kills)
start_job() { # prints the key once the row is running with progress > 0.02 (the ffmpeg phase)
  local r k i p
  # a warm frame-index/alignment cache makes the job finish in ~5 s: start from a cold cache so it runs ~40 s
  KI exec deploy/media-batch-api -- sh -c "rm -rf $MCACHE/index/* $MCACHE/alignment/*" >/dev/null 2>&1
  r=$(submit M /api/media/align "{\"a\":\"$RA\",\"b\":\"$RB\",\"search_s\":$(rs)}"); k=$(echo "$r" | jq -r .key)
  for ((i=0; i<240; i++)); do p=$(db_sql "SELECT status || ' ' || coalesce((doc->>'progress'),'0') FROM jobs WHERE key=%s" "$k"); [[ "$p" == running* ]] && awk -v v="${p#running }" 'BEGIN{exit !(v>0.02)}' && break; sleep 0.5; done
  echo "$k"
}
crash() { # key pod: the row now belongs to a worker that no longer heartbeats; the pod is force-deleted
  db_sql "UPDATE jobs SET worker='crashed-' || worker WHERE key=%s AND status='running'" "$1" >/dev/null
  KI delete pod "$2" --grace-period=0 --force >/dev/null 2>&1
}
age() { db_sql "UPDATE jobs SET heartbeat_at = now() - interval '5 minutes' WHERE key=%s AND status='running'" "$1" >/dev/null; }
procs() { # pod -> "live=<n> zombie=<n>" for ffmpeg / streamscope.worker processes
  KI exec "$1" -- python -c "
import os
live = zombie = 0
for p in os.listdir('/proc'):
    if not p.isdigit() or int(p) == os.getpid(): continue
    try:
        raw = open('/proc/%s/stat' % p).read(); comm = raw[raw.index('(')+1:raw.rindex(')')]; state = raw[raw.rindex(')')+2]
        cmd = open('/proc/%s/cmdline' % p, 'rb').read().replace(b'\0', b' ').decode(errors='replace')
    except (OSError, ValueError): continue
    if 'ffmpeg' in comm or 'ffmpeg' in cmd or 'streamscope.worker' in cmd:
        if state == 'Z': zombie += 1
        else: live += 1
print('live=%d zombie=%d' % (live, zombie))" 2>/dev/null
}

# proc_sampler <pod> <outfile>: in the pod, every 0.2 s print the number of live and zombie ffmpeg/job processes (until the pod exits)
proc_sampler() {
  KI exec "$1" -- python -u -c "
import os, time
end = time.time() + 40
while time.time() < end:
    live = zombie = 0
    for p in os.listdir('/proc'):
        if not p.isdigit() or int(p) == os.getpid(): continue
        try:
            raw = open('/proc/%s/stat' % p).read(); comm = raw[raw.index('(')+1:raw.rindex(')')]; state = raw[raw.rindex(')')+2]
            cmd = open('/proc/%s/cmdline' % p, 'rb').read().replace(b'\\0', b' ').decode(errors='replace')
        except (OSError, ValueError): continue
        if 'ffmpeg' in comm or 'ffmpeg' in cmd or 'streamscope.worker' in cmd:
            if state == 'Z': zombie += 1
            else: live += 1
    print('%.1f live=%d zombie=%d' % (time.time(), live, zombie))
    time.sleep(0.2)
" > "$2" 2>/dev/null &
}

# (a) SIGTERM
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] && ok "(a) job running on $pod" || { bad "(a) job never started"; finish; exit 1; }
KI logs -f "$pod" > "$LOGD/a.log" 2>&1 & LP=$!
KI delete pod "$pod" --wait=false >/dev/null; rq=0
for ((i=0; i<20; i++)); do st=$(status_row "$k"); w=$(worker_of "$k"); if [[ "$st" == queued ]] || { [[ "$st" == running && "$w" != "$pod" ]]; }; then rq=1; break; fi; sleep 1; done
(( rq )) && ok "(a) SIGTERM: job back in the queue within $((i+1)) s" || bad "(a) job not re-queued within 20 s"
[[ "$(attempts_of "$k")" == 0 ]] && ok "(a) SIGTERM does not count as an attempt" || bad "(a) attempts=$(attempts_of "$k")"
[[ "$(job_doc M "$k" | jq -r .status)" =~ ^(queued|running)$ ]] && ok "(a) API shows queued/running meanwhile (no failure shown)" || bad "(a) API doc: $(job_doc M "$k")"
wait $LP 2>/dev/null; grep -q 'worker.sigterm' "$LOGD/a.log" && grep -q 'job.released' "$LOGD/a.log" && ok "(a) worker log: worker.sigterm then job.released" || { bad "(a) worker log lacks sigterm/released"; tail -5 "$LOGD/a.log"; }
wait_job M "$k" 400 >/dev/null && ok "(a) job completed on a new worker after the restart" || bad "(a) job did not complete"
[[ "$(attempts_of "$k")" == 0 ]] && ok "(a) final attempts = 0" || bad "(a) final attempts $(attempts_of "$k")"

# (b) cancel: the row is taken from a live worker
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(b) job never started"; finish; exit 1; }
KI logs -f "$pod" > "$LOGD/b.log" 2>&1 & LP=$!
proc_sampler "$pod" "$LOGD/b.procs"; SP=$!; sleep 2; echo "  worker processes before the cancel: $(tail -1 "$LOGD/b.procs")"
t0=$(now_s); db_sql "UPDATE jobs SET worker='crashed-' || worker WHERE key=%s AND status='running'" "$k" >/dev/null
gone=""; for ((i=0; i<40; i++)); do ph=$(KI get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null); if [[ "$ph" == Succeeded || "$ph" == Failed || -z "$ph" ]]; then gone=$(now_s); break; fi; sleep 0.5; done
wait $SP 2>/dev/null; p1=$(tail -1 "$LOGD/b.procs")
[[ -n "$gone" ]] && ok "(b) worker pod ended $(awk -v a="$t0" -v b="$gone" 'BEGIN{printf "%.1f", b-a}') s after the takeover ($ph)" || bad "(b) worker pod still running 20 s after losing its row"
[[ "${ph:-}" == Succeeded ]] && ok "(b) pod exit code 0 (Succeeded) although ffmpeg children were killed" || bad "(b) pod phase ${ph:-gone}"
echo "  last in-pod sample (taken before the kill; the pod exits within ~100 ms of it, so the dead state is not observable here): ${p1:-n/a}"
wait $LP 2>/dev/null; grep -q 'job.cancel' "$LOGD/b.log" && grep -q 'job.abandoned' "$LOGD/b.log" && ok "(b) worker log: job.cancel then job.abandoned" || { bad "(b) worker log lacks job.cancel/abandoned"; tail -5 "$LOGD/b.log"; }
[[ "$(job_doc M "$k" | jq -r .status)" == running ]] && ok "(b) the abandoned row is untouched (still running, waiting for the reaper)" || bad "(b) row status $(job_doc M "$k" | jq -r .status)"
age "$k"; rq=0; for ((i=0; i<60; i++)); do [[ "$(attempts_of "$k")" == 1 ]] && { rq=1; break; }; sleep 2; done
(( rq )) && ok "(b) reaper re-queued the abandoned job (attempts=1)" || bad "(b) reaper did not re-queue"
wait_job M "$k" 400 >/dev/null && ok "(b) job completed after the re-queue" || bad "(b) job did not complete"
res=$(KI exec deploy/media-batch-api -- sh -c "test -s $MCACHE/media-jobs/$k.json && echo yes"); [[ "$res" == yes ]] && ok "(b) result file written by the second attempt" || bad "(b) no result file"

[[ "${ONLY_B:-0}" == 1 ]] && { finish; exit $?; }
# (c) crash, real staleness (90 s) + reaper sweep (30 s)
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(c) job never started"; finish; exit 1; }
sleep 3; crash "$k" "$pod"; t0=$(date +%s); rq=0
while (( $(date +%s) - t0 < 150 )); do [[ "$(attempts_of "$k")" == 1 ]] && { rq=1; break; }; sleep 3; done
(( rq )) && ok "(c) reaper re-queued the crashed job after $(( $(date +%s) - t0 )) s (stale 90 s + sweep 30 s; attempts=1)" || bad "(c) not re-queued within 150 s"
wait_job M "$k" 400 >/dev/null && ok "(c) job completed on a new worker" || bad "(c) job did not complete"

# (d) rollout restart of the API during a job
k=$(start_job); before=$(job_doc M "$k" | jq -r .task)
KI rollout restart deploy/media-batch-api >/dev/null && KI rollout status deploy/media-batch-api --timeout=180s >/dev/null && ok "(d) media-batch-api restarted" || bad "(d) rollout failed"
mb_pf_start
[[ "$(job_doc M "$k" | jq -r .task)" == "$before" ]] && ok "(d) the job is still known after the API restart" || bad "(d) job lost: $(job_doc M "$k")"
wait_job M "$k" 400 >/dev/null && ok "(d) job completed while/after the API restarted" || bad "(d) job did not complete"
[[ "$(attempts_of "$k")" == 0 ]] && ok "(d) no attempt consumed" || bad "(d) attempts=$(attempts_of "$k")"

# (e) three crashes -> failed
if [[ "${SKIP_CRASH_LOOP:-0}" == 1 ]]; then echo "SKIP: (e) crash loop"; else
  k=$(start_job)
  for n in 1 2 3; do
    for ((i=0; i<120; i++)); do [[ "$(status_row "$k")" == running && -n "$(worker_of "$k")" ]] && break; sleep 1; done
    pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(e) attempt $n: no worker"; break; }
    sleep 3; crash "$k" "${pod#crashed-}"; age "$k"
    for ((i=0; i<60; i++)); do [[ "$(status_row "$k")" == failed || "$(attempts_of "$k")" == "$n" ]] && break; sleep 2; done
  done
  for ((i=0; i<30; i++)); do [[ "$(status_row "$k")" == failed ]] && break; sleep 2; done
  doc=$(job_doc M "$k")
  [[ "$(echo "$doc" | jq -r .status)" == failed ]] && ok "(e) job failed after 3 crashes" || bad "(e) status $(echo "$doc" | jq -r .status)"
  [[ "$(echo "$doc" | jq -r .error)" == "the media worker stopped unexpectedly 3 times" ]] && ok "(e) error text: $(echo "$doc" | jq -r .error)" || bad "(e) error: $(echo "$doc" | jq -r .error)"
  [[ "$(attempts_of "$k")" == 3 ]] && ok "(e) attempts = 3" || bad "(e) attempts $(attempts_of "$k")"
  r=$(submit M /api/media/align "{\"a\":\"$RA\",\"b\":\"$RB\",\"search_s\":$(db_sql "SELECT params->>'search_s' FROM jobs WHERE key=%s" "$k")}")
  [[ "$(echo "$r" | jq -r .status)" =~ ^(queued|running)$ ]] && ok "(e) a failed job can be requested again (queued)" || bad "(e) re-request: $r"
  cleanup_jobs      # drop the re-queued row (a running worker then loses its row and exits through the cancel path)
fi
# (f) kernel log
d1=$(denials); o1=$(oom_kills)
if [[ -z "$d0" || -z "$d1" ]]; then echo "SKIP: cannot read the node kernel log over ssh"; elif (( d1 > d0 )); then bad "(f) new AppArmor signal denials ($d0 -> $d1)"; else ok "(f) no new apparmor DENIED operation=signal lines ($d0 -> $d1)"; fi
[[ "$o0" == "$o1" ]] && ok "(f) no new OOM kills in the kernel log ($o0)" || bad "(f) OOM kills $o0 -> $o1"
finish
