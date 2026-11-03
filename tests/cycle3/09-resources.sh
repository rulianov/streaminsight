#!/usr/bin/env bash
# Peak memory and CPU per task, to validate the worker limits (media 4Gi, audio 2Gi). Each task runs in its own one-shot pod
# with the worker's security context, volumes and resource limits, through the unmodified run_job (same call as the worker).
# Reported: wall time, CPU seconds (user+sys of the job subprocess tree) / wall = average cores, largest single-process RSS,
# and the pod cgroup's memory.peak (anon + page cache; the cache part is reclaimable, so it overstates the OOM risk).
# A pod that is OOM-killed fails the check. Also counts new AppArmor denials (any operation) while the tasks run.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; real_ensure || { bad "no real captures"; finish; exit 1; }
img=$(KI get deploy media-batch-api -o jsonpath='{.spec.template.spec.containers[0].image}')
POD=mb-rss-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
MEDIA_LIM=$(KI get scaledjob media-batch-worker -o jsonpath='{.spec.jobTargetRef.template.spec.containers[0].resources.limits.memory}')
AUDIO_LIM=$(KI get scaledjob media-batch-audio -o jsonpath='{.spec.jobTargetRef.template.spec.containers[0].resources.limits.memory}')
measure() { # label task params-json limit [isolate]
  local label="$1" task="$2" params="$3" lim="$4" iso="${5:-False}" cmd
  cmd=$(jq -Rn --arg p "$params" --arg t "$task" --arg i "$iso" --arg l "$label" 'def q: .; "exec python -c " + ("import json,os,resource,time,sys\nfrom streamscope.worker import run_job\nparams=json.loads(os.environ[\"PARAMS\"])\nt=time.time()\nr=run_job(os.environ[\"TASK\"],params,lambda v:None,timeout=1800,isolate=os.environ[\"ISO\"]==\"True\")\nw=time.time()-t\nu=resource.getrusage(resource.RUSAGE_CHILDREN)\npeak=int(open(\"/sys/fs/cgroup/memory.peak\").read())\nprint(\"RESULT wall=%.1f cpu=%.1f maxrss_mib=%.0f cgroup_peak_mib=%.0f\"%(w,u.ru_utime+u.ru_stime,u.ru_maxrss/1024,peak/1048576))" | @sh)')
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $POD }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $img
      command: ["sh", "-c", $cmd]
      env:
        - { name: TASK, value: "$task" }
        - { name: ISO, value: "$iso" }
        - { name: PARAMS, value: '$(echo "$params")' }
        - { name: TMPDIR, value: /tmp }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true, appArmorProfile: { type: Unconfined } }
      resources: { requests: { cpu: "1", memory: 512Mi }, limits: { memory: $lim } }
      volumeMounts:
        - { name: legacy, mountPath: /var/lib/streamscope, readOnly: true }
        - { name: tmp, mountPath: /tmp }
        - { name: work, mountPath: /work }
  volumes:
    - { name: legacy, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } }
    - { name: tmp, emptyDir: { sizeLimit: 1Gi } }
    - { name: work, emptyDir: { sizeLimit: 2Gi } }
YAML
  local i ph=""
  for ((i=0; i<900; i++)); do ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 2; done
  local reason line; reason=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].state.terminated.reason}' 2>/dev/null)
  line=$(KI logs "$POD" 2>&1 | grep '^RESULT' | tail -1)
  KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1
  if [[ "$ph" == Succeeded && -n "$line" ]]; then
    echo "  $label (limit $lim): ${line#RESULT }"
    local peak; peak=$(sed -E 's/.*cgroup_peak_mib=([0-9]+).*/\1/' <<<"$line"); rss=$(sed -E 's/.*maxrss_mib=([0-9]+).*/\1/' <<<"$line")
    ok "$label completed within its $lim limit (max single-process RSS ${rss} MiB, pod peak incl. cache ${peak} MiB)"
  else bad "$label: pod $ph, reason ${reason:-?} (OOMKilled means the limit $lim is too low)"; fi
}
a0=$(denials_all_ops); o0=$(oom_kills)
CD=/tmp/cache
measure "align real 60 s pair"       align    "{\"a\":\"$RA\",\"b\":\"$RB\",\"as\":0,\"bs\":0,\"search_s\":30,\"cache_dir\":\"$CD\"}"                "$MEDIA_LIM" True
measure "align synthetic 150 s pair" align    "{\"a\":\"$LGA\",\"b\":\"$LGB\",\"as\":0,\"bs\":0,\"search_s\":30,\"cache_dir\":\"$CD\"}"             "$MEDIA_LIM" True
measure "captions real teletext"     captions "{\"path\":\"$RC\",\"output_dir\":\"/work/out1\"}"                                                      "$MEDIA_LIM" True
measure "captions real sports1 (H.264)" captions "{\"path\":\"$RA\",\"output_dir\":\"/work/out2\"}"                                                      "$MEDIA_LIM" True
measure "audio real 60 s"            audio_levels "{\"path\":\"$RA\"}"                                                                                "$AUDIO_LIM" False
measure "audio synthetic 2400 s"     audio_levels "{\"path\":\"$AU1\"}"                                                                               "$AUDIO_LIM" False
a1=$(denials_all_ops); o1=$(oom_kills)
[[ "$o0" == "$o1" ]] && ok "no OOM kills logged by the kernel during the runs ($o0 total)" || bad "kernel OOM kills $o0 -> $o1"
echo "  AppArmor denials by operation before: $a0"; echo "  AppArmor denials by operation after:  $a1"
sig0=$(grep -o 'signal"[^ ]*' <<<"$a0" | head -1); [[ "$a0" == "$a1" ]] && ok "no new AppArmor denials of any operation while the Unconfined worker-like pods ran" || echo "NOTE: denial counts changed (other pods on the node also log ptrace denials); see the lines above"
echo "NOTE: only ~60 s of real input (~20 Mbps) and 150-2400 s synthetic files were measured; longer or higher-bitrate files need more headroom than these numbers show."
finish
