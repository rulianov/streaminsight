#!/usr/bin/env bash
# 6.6 Scaling 0 -> 1 -> 0 (KEDA ScaledJobs, one Job per claimed row): idle = 0 Jobs; one align job -> a media-batch-worker Job
# within 30 s and 0 again within 60 s of completion; three captions jobs never run more than 1 Job at a time; three audio
# POSTs run 2 Jobs concurrently (scalingStrategy accurate), never 3, the third starts when one ends; an audio job and a
# captions job run side by side. A sampler records the active Jobs of both ScaledJobs twice per second.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
SAMPLES=$(mktemp); trap 'rm -f "$SAMPLES"; cleanup' EXIT
sampler_start() { : > "$SAMPLES"
  ( while :; do
      K -n "$ING_NS" get jobs -l 'app.kubernetes.io/component in (media-batch-worker,media-batch-audio)' \
        -o jsonpath='{range .items[*]}{.metadata.labels.app\.kubernetes\.io/component}{" "}{.status.active}{"\n"}{end}' 2>/dev/null \
        | awk -v t="$(date +%s)" '$2==1{c[$1]++} END{print t, c["media-batch-worker"]+0, c["media-batch-audio"]+0}' >> "$SAMPLES"
      sleep 0.5
    done ) & SAMPLER_PID=$!; }
sampler_stop() { kill "$SAMPLER_PID" 2>/dev/null; wait "$SAMPLER_PID" 2>/dev/null; SAMPLER_PID=""; }
maxcol() { awk -v c="$1" 'BEGIN{m=0}{if($c>m)m=$c}END{print m}' "$SAMPLES"; }
both() { awk '$2>=1 && $3>=1{n++}END{print n+0}' "$SAMPLES"; }
two_audio() { awk '$3>=2{n++}END{print n+0}' "$SAMPLES"; }
fresh() { KI exec deploy/legacy-core -c legacy-core -- touch "$@"; }      # new mtime = new job key (no cache hit)
post_audio() { submit M /api/audio "{\"path\":\"$1\"}" >/dev/null; }
rs() { python3 -c "import random;print(round(random.uniform(5,9.9),3))"; }

# 1. idle
wait_idle 90
[[ "$(active_jobs media-batch-worker)" == 0 && "$(active_jobs media-batch-audio)" == 0 ]] && ok "idle: 0 Jobs for both ScaledJobs" || bad "idle: Jobs present"
[[ -z "$(live_worker_pods)" ]] && ok "idle: no worker pods" || bad "idle: worker pods exist: $(live_worker_pods)"
# 2. one align job: 0 -> 1 -> 0
sampler_start
fresh "$ALA" "$ALB"
r=$(submit M /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"search_s\":$(rs)}"); k=$(echo "$r" | jq -r .key); t0=$(now_s)
up=""; for ((i=0; i<120; i++)); do [[ "$(active_jobs media-batch-worker)" -ge 1 ]] && { up=$(now_s); break; }; sleep 0.5; done
[[ -n "$up" ]] && awk -v a="$t0" -v b="$up" 'BEGIN{exit !(b-a<=30)}' && ok "scale-up: worker Job after $(awk -v a="$t0" -v b="$up" 'BEGIN{printf "%.1f", b-a}') s (limit 30)" || bad "no worker Job within 30 s"
wait_job M "$k" >/dev/null && ok "align job completed" || bad "align job did not complete"
t1=$(now_s); dn=""; for ((i=0; i<240; i++)); do [[ "$(active_jobs media-batch-worker)" == 0 ]] && { dn=$(now_s); break; }; sleep 0.5; done
[[ -n "$dn" ]] && awk -v a="$t1" -v b="$dn" 'BEGIN{exit !(b-a<=60)}' && ok "scale-down: 0 Jobs $(awk -v a="$t1" -v b="$dn" 'BEGIN{printf "%.1f", b-a}') s after completion (limit 60)" || bad "worker Job still active 60 s after completion"
sleep 12; [[ "$(active_jobs media-batch-worker)" == 0 ]] && ok "no new Job for an empty queue" || bad "a Job appeared for an empty queue"
# 3. three captions jobs: never more than 1 Job
fresh "$CC" "$CC2" "$CC3"; : > "$SAMPLES"
for f in "$CC" "$CC2" "$CC3"; do submit M /api/media/captions "{\"path\":\"$f\"}" >/dev/null; done
keys=$(awk '$1=="M"{print $2}' "$TRACK_FILE" | tail -3); n=0
for k in $keys; do wait_job M "$k" >/dev/null && n=$((n+1)); done
[[ $n -eq 3 ]] && ok "three captions jobs completed" || bad "only $n of 3 captions jobs completed"
m=$(maxcol 2); [[ "$m" -le 1 && "$m" -ge 1 ]] && ok "max concurrent media-batch-worker Jobs = $m (<= 1, as Semaphore(1))" || bad "max concurrent worker Jobs = $m"
# 4. three audio jobs: 2 at a time
wait_idle 60; fresh "$AU1" "$AU2" "$AU3"; : > "$SAMPLES"
for f in "$AU1" "$AU2" "$AU3"; do post_audio "$f"; done
for f in "$AU1" "$AU2" "$AU3"; do wait_audio M "$f" >/dev/null && echo "audio done: $(basename "$f")" || bad "audio job for $f did not complete"; done
m=$(maxcol 3); t=$(two_audio)
[[ "$m" == 2 ]] && ok "max concurrent media-batch-audio Jobs = 2 (never 3), 2 at once for $t samples" || bad "max concurrent audio Jobs = $m"
[[ "$t" -ge 2 ]] && ok "two audio Jobs ran concurrently (accurate strategy)" || bad "audio jobs never overlapped"
# 5. audio + captions side by side
wait_idle 60; fresh "$AU1" "$CC"; : > "$SAMPLES"
post_audio "$AU1"; submit M /api/media/captions "{\"path\":\"$CC\"}" >/dev/null; kc=$(awk '$1=="M"{print $2}' "$TRACK_FILE" | tail -1)
wait_audio M "$AU1" >/dev/null && wait_job M "$kc" >/dev/null && ok "audio and captions jobs both completed" || bad "audio/captions pair did not complete"
b=$(both); [[ "$b" -ge 1 ]] && ok "audio Job and captions Job active in the same sample ($b samples): independent slots" || bad "audio and captions never overlapped (they should: separate ScaledJobs)"
# 6. back to zero
wait_idle 90 && [[ "$(active_jobs media-batch-worker)" == 0 && "$(active_jobs media-batch-audio)" == 0 ]] && ok "back to 0 Jobs on both ScaledJobs" || bad "Jobs remain after the tests"
sampler_stop
# 7. failed/pod restarts
r=$(KI get pods -l 'app.kubernetes.io/component in (media-batch-worker,media-batch-audio)' -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].restartCount}{" "}{.status.containerStatuses[0].state.terminated.exitCode}{"\n"}{end}')
bad_pods=$(echo "$r" | awk 'NF && ($2!=0 || $3!=0 && $3!="")')
[[ -z "$bad_pods" ]] && ok "all worker pods exited 0 with 0 restarts ($(echo "$r" | grep -c .) pods kept by ttl)" || { bad "worker pods with restarts / non-zero exit"; echo "$bad_pods"; }
finish
