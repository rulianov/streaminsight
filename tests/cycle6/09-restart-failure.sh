#!/usr/bin/env bash
# 7.6 Restart and failure on the real stack (cycle 2/3/4 methods), job = PROGF (about 45 s of analysis):
#  (a) SIGTERM of the worker pod (kubectl delete pod): row back to queued within 2 s (list shows running 0.0), attempts not consumed, a new Job takes it,
#      completes with a report equal to the monolith's; worker log worker.sigterm then job.released
#  (b) cancel: row deleted under a live worker -> pod ends Succeeded, job.cancel + job.abandoned, nothing published; and the relabel variant (what the
#      reaper does): pod Succeeded, row untouched, reaper re-queues after the heartbeat is aged, job completes
#  (c) crash (relabel + force delete): reaped within 120 s (+ pod delete latency), completes on a new worker
#  (d) three crashes -> failed with 'Service restarted before analysis completed', attempts 3, analysis.done(failed) published, no row left running/queued
#  (e) child kill (psutil kill of `streamscope.worker` in the worker pod): failed with the run_job text, pod Succeeded
#  (f) rollout restart of ts-analysis-api during a job: the job is intact and completes
#  (g) kernel log: no new apparmor DENIED operation=signal lines of our workloads, no new OOM kills
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; tools_start >/dev/null
W=$(mktemp -d); trap 'rm -rf "$W"; tools_stop; cleanup' EXIT
source "$(dirname "$0")/parity-lib.sh"
d0=$(denials); o0=$(oom_kills); seq0=$(nats_tool last-seq)
wait_idle 90 >/dev/null
# the monolith's own analysis of PROGF is the reference for "equal report"
lid=$(analyze L "$PROGF"); wait_analysis L "$lid" 400 && curl -s "$L/api/analysis/$lid" > "$W/ref.L" && ok "reference: monolith analysis $lid of the long file complete ($(wc -c < "$W/ref.L" | tr -d ' ') bytes)" || bad "L reference analysis failed"
start_job() { # prints the id once the row is running with progress > 0.05
  local id i p; id=$(analyze P "$PROGF")
  for ((i=0; i<240; i++)); do p=$(db_sql "SELECT status || ' ' || coalesce(progress,0) FROM analyses WHERE id=%s" "$id"); [[ "$p" == running* ]] && awk -v v="${p#running }" 'BEGIN{exit !(v>0.05)}' && break; sleep 0.5; done
  echo "$id"
}
crash() { db_sql "UPDATE analyses SET worker='crashed-' || worker WHERE id=%s AND status='running'" "$1" >/dev/null; KI delete pod "$2" --grace-period=0 --force >/dev/null 2>&1; }
age() { db_sql "UPDATE analyses SET heartbeat_at = now() - interval '5 minutes' WHERE id=%s AND status='running'" "$1" >/dev/null; }
same_report() { # P id : equal to the monolith's reference (volatile list), roundtrip
  curl -s "$P/api/analysis/$1" > "$W/p.$1"; python3 -I "$CDIR/report_cmp.py" "$W/ref.L" "$W/p.$1" --roundtrip | tail -2 | tr '\n' ' '; python3 -I "$CDIR/report_cmp.py" "$W/ref.L" "$W/p.$1" --roundtrip >/dev/null
}
# ---- (a) SIGTERM ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] && ok "(a) job $k running on $pod (progress $(db_sql "SELECT progress FROM analyses WHERE id=%s" "$k"))" || { bad "(a) job never started"; finish; exit 1; }
KI logs -f "$pod" > "$W/a.log" 2>&1 & LP=$!
WP=$(watch_row "$k" "$W/a.watch" 70); sleep 2
t0=$(now_s); KI delete pod "$pod" --wait=false >/dev/null; rq=0
for ((i=0; i<60; i++)); do grep -q ' queued ' "$W/a.watch" && { rq=1; break; }; sleep 0.25; done
dt=$(awk -v a="$t0" -v b="$(now_s)" 'BEGIN{printf "%.1f", b-a}')
sleep 1; qts=$(awk '$2=="queued"{print $1; exit}' "$W/a.watch")
row=$(list_row "$k"); echo "  (a) list row meanwhile: $(echo "$row" | jq -c '[.status,.progress]')"
[[ "$(echo "$row" | jq -c '[.status,.progress]')" == '["running",0]' || "$(echo "$row" | jq -c '.status')" == '"running"' ]] && ok "(a) the list shows the re-queued row as running (never failed/missing)" || bad "(a) list row: $row"
[[ "$(attempts_of "$k")" == 0 || "$(attempts_of "$k")" == 1 ]] && echo "  (a) attempts right after the release: $(attempts_of "$k") (0 while queued, 1 once the next worker claimed it)"
wait $LP 2>/dev/null; grep -q 'worker.sigterm' "$W/a.log" && grep -q 'job.released' "$W/a.log" && ok "(a) worker log: worker.sigterm then job.released" || { bad "(a) worker log lacks sigterm/released"; tail -3 "$W/a.log"; }
sts=$(grep 'worker.sigterm' "$W/a.log" | head -1 | jq -r .ts)
echo "  (a) timeline: delete call at +0 s, SIGTERM seen by the worker at +$(awk -v a="$t0" -v b="$sts" 'BEGIN{printf "%.2f", b-a}') s, row queued at +$(awk -v a="$t0" -v b="$qts" 'BEGIN{printf "%.2f", b-a}') s; watch: $(tr '\n' ';' < "$W/a.watch" | sed 's/[0-9]\{10\}\.[0-9]*/T/g' | cut -c1-200)"
[[ -n "$qts" && -n "$sts" ]] && awk -v a="$sts" -v b="$qts" 'BEGIN{exit !(b-a<=2 && b>=a)}' && ok "(a) the row was back in the queue $(awk -v a="$sts" -v b="$qts" 'BEGIN{printf "%.2f", b-a}') s after the worker got SIGTERM (<= 2 s)" || bad "(a) queued at $qts, sigterm at $sts"
wait_analysis P "$k" 400 && ok "(a) job completed on a new worker" || bad "(a) job did not complete"
[[ "$(attempts_of "$k")" == 1 ]] && ok "(a) final attempts = 1 (the interrupted run was not counted)" || bad "(a) final attempts $(attempts_of "$k")"
same_report "$k" && ok "(a) report after the restart equals the monolith's (key order, text round trip)" || bad "(a) report differs from L"
wait_idle 90 >/dev/null
# ---- (b1) cancel: row deleted under a live worker ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(b) job never started"; finish; exit 1; }
KI logs -f "$pod" > "$W/b.log" 2>&1 & LP=$!
t0=$(now_s); db_sql "DELETE FROM analyses WHERE id=%s" "$k" >/dev/null
for ((i=0; i<80; i++)); do ph=$(KI get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed || -z "$ph" ]] && break; sleep 0.5; done
dt=$(awk -v a="$t0" -v b="$(now_s)" 'BEGIN{printf "%.1f", b-a}')
[[ "${ph:-}" == Succeeded ]] && awk -v d="$dt" 'BEGIN{exit !(d<=15)}' && ok "(b) worker pod ended Succeeded ${dt}s after its row was deleted" || bad "(b) pod phase '${ph:-gone}' after $dt s"
wait $LP 2>/dev/null; grep -q 'job.cancel' "$W/b.log" && grep -q 'job.abandoned' "$W/b.log" && ok "(b) worker log: job.cancel then job.abandoned" || { bad "(b) worker log lacks job.cancel/abandoned"; tail -4 "$W/b.log"; }
[[ "$(code "$P/api/analysis/$k")" == 404 ]] && ok "(b) the deleted analysis is 404 (nothing re-created by the worker)" || bad "(b) row came back"
[[ "$(db_sql "SELECT count(*) FROM outbox")" == 0 ]] && ok "(b) nothing published for the cancelled job (outbox empty)" || bad "(b) outbox rows after cancel"
# ---- (b2) relabel variant (what the reaper does) ----
k=$(start_job); pod=$(worker_of "$k")
KI logs -f "$pod" > "$W/b2.log" 2>&1 & LP=$!
db_sql "UPDATE analyses SET worker='crashed-' || worker WHERE id=%s AND status='running'" "$k" >/dev/null
for ((i=0; i<80; i++)); do ph=$(KI get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed || -z "$ph" ]] && break; sleep 0.5; done
[[ "${ph:-}" == Succeeded ]] && ok "(b2) worker that lost its row ended Succeeded" || bad "(b2) phase ${ph:-gone}"
wait $LP 2>/dev/null; grep -q 'job.abandoned' "$W/b2.log" && ok "(b2) job.abandoned logged" || bad "(b2) no job.abandoned"
[[ "$(status_row "$k")" == running ]] && ok "(b2) abandoned row untouched (running, waiting for the reaper)" || bad "(b2) row $(status_row "$k")"
age "$k"; rq=0; for ((i=0; i<60; i++)); do [[ "$(status_row "$k")" == queued || "$(worker_of "$k")" != crashed-* && "$(status_row "$k")" == running ]] && { rq=1; break; }; sleep 2; done
(( rq )) && ok "(b2) reaper re-queued the abandoned row (heartbeat aged 5 min)" || bad "(b2) reaper did not re-queue"
wait_analysis P "$k" 400 && ok "(b2) job completed after the re-queue (attempts $(attempts_of "$k"))" || bad "(b2) job did not complete"
[[ "$(attempts_of "$k")" == 2 ]] && ok "(b2) attempts = 2 (the abandoned run counts: it may have been a crash)" || bad "(b2) attempts $(attempts_of "$k")"
wait_idle 90 >/dev/null
# ---- (c) crash, real staleness (90 s) + reaper sweep (30 s) ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(c) job never started"; finish; exit 1; }
sleep 2; crash "$k" "$pod"; t0=$(date +%s); rq=0
while (( $(date +%s) - t0 < 170 )); do [[ "$(attempts_of "$k")" -ge 2 || "$(status_row "$k")" == queued ]] && { rq=1; break; }; sleep 3; done
dt=$(( $(date +%s) - t0 ))
(( rq )) && ok "(c) reaper re-queued the crashed job after $dt s (stale 90 s + sweep 30 s)" || bad "(c) not re-queued within 170 s"
(( dt <= 125 )) && ok "(c) re-queued within 125 s (120 s + pod delete latency)" || bad "(c) took $dt s"
wait_analysis P "$k" 400 && ok "(c) job completed on a new worker (attempts $(attempts_of "$k"))" || bad "(c) job did not complete"
same_report "$k" && ok "(c) report after the crash recovery equals the monolith's" || bad "(c) report differs"
wait_idle 90 >/dev/null
# ---- (d) three crashes ----
if [[ "${SKIP_CRASH_LOOP:-0}" == 1 ]]; then echo "SKIP: (d) crash loop"; else
  k=$(start_job)
  for n in 1 2 3; do
    for ((i=0; i<120; i++)); do [[ "$(status_row "$k")" == running && -n "$(worker_of "$k")" && "$(worker_of "$k")" != crashed-* ]] && break; sleep 1; done
    pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(d) attempt $n: no worker"; break; }
    sleep 3; crash "$k" "$pod"; age "$k"
    for ((i=0; i<60; i++)); do [[ "$(status_row "$k")" == failed || "$(status_row "$k")" == queued || ( "$(status_row "$k")" == running && "$(worker_of "$k")" != crashed-* ) ]] && break; sleep 2; done
  done
  for ((i=0; i<30; i++)); do [[ "$(status_row "$k")" == failed ]] && break; sleep 2; done
  doc=$(analysis_doc P "$k")
  [[ "$(echo "$doc" | jq -r .status)" == failed ]] && ok "(d) analysis failed after 3 crashes" || bad "(d) status $(echo "$doc" | jq -r .status)"
  [[ "$(echo "$doc" | jq -r .error)" == "Service restarted before analysis completed" ]] && ok "(d) error text: $(echo "$doc" | jq -r .error)" || bad "(d) error: $(echo "$doc" | jq -r .error)"
  [[ "$(attempts_of "$k")" == 3 ]] && ok "(d) attempts = 3" || bad "(d) attempts $(attempts_of "$k")"
  [[ "$(echo "$doc" | jq -c '[.result,(.status)]')" == '[null,"failed"]' ]] && ok "(d) failed detail has result null" || bad "(d) detail $(echo "$doc" | jq -c '[.result]')"
  a=$(curl -s "$P/api/analysis/$k/psi.bin"); [[ "$a" == *"no PSI/SI sections stored"* ]] && ok "(d) PSI of the failed analysis: legacy text" || bad "(d) PSI: $a"
  sleep 6; nats_tool dump 'si.v1.analysis.done' | jq -c 'select((.data|fromjson|.data.analysis_id)=='$k')|.data|fromjson|.data' > "$W/d.done"
  [[ "$(jq -c '[.status,.error]' "$W/d.done")" == '["failed","Service restarted before analysis completed"]' ]] && ok "(d) analysis.done(failed) published for the reaped job" || bad "(d) done event: $(cat "$W/d.done")"
  wait_idle 120 >/dev/null; KI get pods -l app.kubernetes.io/component=worker,app.kubernetes.io/name=ts-analysis -o name | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
fi
# ---- (e) child kill ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(e) job never started"; finish; exit 1; }
KI exec "$pod" -- python -c "
import psutil, os
n = 0
for p in psutil.process_iter(['cmdline']):
    if p.pid != os.getpid() and p.info['cmdline'] and any('streamscope' '.worker' in a for a in p.info['cmdline']):
        p.kill(); n += 1
print('killed', n)"
for ((i=0; i<60; i++)); do [[ "$(status_row "$k")" == failed ]] && break; sleep 1; done
doc=$(analysis_doc P "$k"); [[ "$(echo "$doc" | jq -r .status)" == failed ]] && ok "(e) child kill: analysis failed" || bad "(e) status $(echo "$doc" | jq -r .status)"
[[ "$(echo "$doc" | jq -r .error)" == "analyze job failed (exit -9)" ]] && ok "(e) error text is run_job's: $(echo "$doc" | jq -r .error)" || bad "(e) error '$(echo "$doc" | jq -r .error)'"
for ((i=0; i<30; i++)); do ph=$(KI get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed || -z "$ph" ]] && break; sleep 1; done
[[ "${ph:-Succeeded}" == Succeeded ]] && ok "(e) worker pod Succeeded (the failure is in the row, not in the pod)" || bad "(e) pod phase $ph"
[[ "$(attempts_of "$k")" == 1 ]] && ok "(e) a failed analysis is not retried (attempts 1)" || bad "(e) attempts $(attempts_of "$k")"
[[ "$(analysis_doc P "$k" | jq -c '.result')" == null ]] && ok "(e) result null" || bad "(e) result present"
wait_idle 60 >/dev/null
# ---- (f) rollout restart of the API during a job ----
k=$(start_job); pod=$(worker_of "$k")
KI rollout restart deploy/ts-analysis-api >/dev/null && KI rollout status deploy/ts-analysis-api --timeout=240s >/dev/null && ok "(f) ts-analysis-api restarted during the job" || bad "(f) rollout failed"
ensure_pf() { legacy_pf_start; p_pf_start; }; ensure_pf
s=$(status_row "$k"); [[ "$s" == running || "$s" == complete ]] && ok "(f) the job survived the API restart (status $s, worker $(worker_of "$k"))" || bad "(f) job state $s"
wait_analysis P "$k" 400 && ok "(f) job completed while/after the API restarted" || bad "(f) job did not complete"
[[ "$(attempts_of "$k")" == 1 ]] && ok "(f) no attempt consumed by the API restart" || bad "(f) attempts $(attempts_of "$k")"
same_report "$k" && ok "(f) report equal to the monolith's" || bad "(f) report differs"
# ---- (g) kernel log ----
d1=$(denials); o1=$(oom_kills)
if [[ -z "$d0" || -z "$d1" ]]; then echo "SKIP: cannot read the node kernel log over ssh"; elif (( d1 > d0 )); then bad "(g) new AppArmor signal denials of our workloads ($d0 -> $d1)"; else ok "(g) no new apparmor DENIED operation=signal lines ($d0 -> $d1)"; fi
(( o1 <= o0 )) && ok "(g) no new OOM kills in the kernel log ($o0 -> $o1; the ring buffer rotates, a lower count is not a new kill)" || bad "(g) OOM kills $o0 -> $o1"
[[ "$(active_rows)" == 0 ]] && ok "no row left queued/running at the end (the store.py:94 rule)" || { bad "rows left active: $(db_sql "SELECT id,status FROM analyses WHERE status IN ('queued','running')" | tr '\n' ' ')"; }
finish
