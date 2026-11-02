#!/usr/bin/env bash
# Cancel (DELETE) a running comparison: the process group dies within 10 s (exercises the AppArmor Unconfined fix),
# row and result are gone, no new kernel AppArmor signal denials. Deleting a queued job removes it and it never runs.
# Needs the comparison to last long enough: raise CLIP_SECONDS (e.g. 30) with FORCE_MEDIA=1 if it completes too fast.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
CANCEL_AT="${CANCEL_AT:-0.3}"
now_s() { python3 -c "import time; print(time.time())"; }
denials() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" 'sudo -n journalctl -k --since "-10min" --no-pager 2>/dev/null | grep -c "apparmor=\"DENIED\" operation=\"signal\""' 2>/dev/null; }
d0=$(denials || true)
r=$(submit "$P" "$(body_one true)"); id=$(echo "$r" | jq -r '.[0].id')
[[ -n "$id" && "$id" != null ]] && ok "submitted $id" || { bad "submit failed: $r"; finish; exit 1; }
wait_status "$P" "$id" running 90 && ok "running" || { bad "never started"; finish; exit 1; }
pod=$(wait_worker_pod 30) || { bad "no running worker pod"; finish; exit 1; }
msg=$(wait_progress "$P" "$id" "$CANCEL_AT" 300) && ok "progress >= $CANCEL_AT" || { bad "cannot cancel mid-run: $msg (use a longer CLIP_SECONDS)"; finish; exit 1; }
t0=$(now_s)
resp=$(curl -s --max-time 10 -X DELETE "$P/api/pq/jobs/$id"); t1=$(now_s)
[[ "$resp" == "{\"deleted\":\"$id\"}" ]] && ok "DELETE answered $resp" || bad "DELETE answered: $resp"
awk -v a="$t0" -v b="$t1" 'BEGIN{exit !(b-a<2)}' && ok "DELETE returned immediately" || bad "DELETE was slow"
gone=0
for ((i=0; i<20; i++)); do
  # Count processes of the comparison (pgrep may be missing in the image, so scan /proc with python). exec fails once the pod is gone.
  alive=$(KI exec "$pod" -- python -c "
import os
n = 0
for p in os.listdir('/proc'):
    if p.isdigit() and int(p) != os.getpid():
        try:
            c = open('/proc/%s/cmdline' % p, 'rb').read().replace(b'\\0', b' ').decode(errors='replace')
        except OSError:
            continue
        if 'ffmpeg' in c or 'streamscope.worker' in c:
            n += 1
print(n)" 2>/dev/null) || { gone=1; break; }
  [[ "${alive:-1}" == "0" ]] && { gone=1; break; }
  sleep 0.5
done
t2=$(now_s)
(( gone )) && awk -v a="$t1" -v b="$t2" 'BEGIN{exit !(b-a<=10)}' && ok "ffmpeg/streamscope.worker gone within 10 s ($(awk -v a="$t1" -v b="$t2" 'BEGIN{printf "%.1f", b-a}') s)" || bad "comparison processes still alive 10 s after DELETE"
[[ "$(status_of "$P" "$id")" == "comparison not found" ]] && ok "job row is gone" || bad "job still exists: $(status_of "$P" "$id")"
n=$(KI exec deploy/pq-api -- sh -c "ls /var/lib/pq-service/results | grep -c $id" 2>/dev/null); [[ "${n:-0}" == "0" ]] && ok "result file is gone" || bad "result file still present"
# The Job pod ends (exit 0) and KEDA scales back.
for ((i=0; i<60; i++)); do [[ "$(worker_pods | awk '$2=="Running"||$2=="Pending"' | grep -c .)" == "0" ]] && break; sleep 1; done
[[ "$(worker_pods | awk '$2=="Running"||$2=="Pending"' | grep -c .)" == "0" ]] && ok "worker pod finished, CPU freed" || bad "worker pod still running"
KI logs "$pod" --tail=20 2>/dev/null | grep -q 'job.cancel' && ok "worker logged job.cancel" || echo "NOTE: worker log not available (pod already cleaned up)"
d1=$(denials || true)
if [[ -z "$d0" || -z "$d1" ]]; then echo "SKIP: cannot read the node kernel log over ssh ($NODE_SSH, needs passwordless sudo journalctl): check 'apparmor=\"DENIED\" operation=\"signal\"' by hand"
elif (( d1 > d0 )); then bad "new AppArmor signal denials in the kernel log ($d0 -> $d1)"; else ok "no new AppArmor signal denials ($d0 -> $d1)"; fi
# Queued job: delete before it ever runs (workers paused so it cannot start).
pause_workers
r=$(submit "$P" "$(body_one false ',"max_duration_s":5')"); id2=$(echo "$r" | jq -r '.[0].id')
[[ "$(status_of "$P" "$id2")" == "queued" ]] && ok "second job is queued (workers paused)" || bad "second job not queued"
[[ "$(curl -s -X DELETE "$P/api/pq/jobs/$id2")" == "{\"deleted\":\"$id2\"}" ]] && ok "queued job deleted" || bad "queued delete failed"
unpause_workers; sleep 12
[[ "$(active_jobs)" == "0" ]] && ok "deleted queued job never started a worker" || bad "a worker Job started for a deleted queued job"
[[ "$(curl -s -X DELETE "$P/api/pq/jobs/$id2")" == '{"error":"comparison not found"}' ]] && ok "second DELETE -> comparison not found" || bad "second DELETE answered differently"
finish
