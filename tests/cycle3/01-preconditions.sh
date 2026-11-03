#!/usr/bin/env bash
# 6.0 Preconditions: identical tool binaries and pinned libraries in the legacy-core and media-batch images, staging
# media_dirs matches MB_MEDIA_ROOTS, and uid 10001 can read every file under captures/ and uploads/ (and the whole
# legacy-core-data tree that the mount exposes). Read-only apart from a one-shot test pod.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
sums() { # deploy [-c container] -> "tool hash" lines
  KI exec deploy/$1 "${@:2}" -- sh -c 'for t in ffmpeg ffprobe ccextractor tesseract; do p=$(command -v $t) || { echo "$t MISSING"; continue; }; echo "$t $(sha256sum "$p" | cut -c1-64)"; done' 2>/dev/null
}
a=$(sums legacy-core -c legacy-core); b=$(sums media-batch-api)
[[ -n "$a" && "$a" == "$b" && "$a" != *MISSING* ]] && ok "ffmpeg, ffprobe, ccextractor, tesseract binaries are byte-identical in both images" || { bad "tool binaries differ"; diff <(echo "$a") <(echo "$b"); }
pins() { KI exec deploy/$1 "${@:2}" -- pip freeze 2>/dev/null | grep -iE '^(numpy|srt|defusedxml|psutil)==' | sort; }
a=$(pins legacy-core -c legacy-core); b=$(pins media-batch-api)
[[ -n "$a" && "$a" == "$b" ]] && ok "numpy/srt/defusedxml/psutil versions equal ($(echo $a | tr '\n' ' '))" || { bad "library pins differ"; diff <(echo "$a") <(echo "$b"); }
# The legacy streamscope source in both images is the same baseline (package files hash).
pyh() { KI exec deploy/$1 "${@:2}" -- sh -c 'cd "$(python -c "import streamscope,os;print(os.path.dirname(streamscope.__file__))")" && sha256sum media_jobs.py worker.py captions.py alignment.py audio.py media.py monitor.py app.py | sha256sum | cut -c1-16'; }
[[ "$(pyh legacy-core -c legacy-core 2>/dev/null)" == "$(pyh media-batch-api)" ]] && ok "media_jobs/worker/captions/alignment/audio/media/monitor/app modules identical" || bad "streamscope modules differ between the images"
# media_dirs of the staging config (only that key is printed).
md=$(KI exec deploy/legacy-core -c legacy-core -- python -c "import json;print(json.dumps(json.load(open('/var/lib/streamscope/config/config.json')).get('media_dirs')))" 2>/dev/null)
roots=$(KI get deploy media-batch-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="MB_MEDIA_ROOTS")].value}')
[[ "$md" == "[]" ]] && ok "staging media_dirs = [] (MB_MEDIA_ROOTS=$roots)" || bad "staging media_dirs=$md is not covered by MB_MEDIA_ROOTS=$roots"
# Legacy's other roots.
cd_=$(KI exec deploy/legacy-core -c legacy-core -- python -c "import json;c=json.load(open('/var/lib/streamscope/config/config.json'));print(c['capture_dir'],c['upload_dir'])" 2>/dev/null)
[[ "$cd_" == "/var/lib/streamscope/captures /var/lib/streamscope/uploads" ]] && ok "legacy capture_dir/upload_dir = the media-batch roots" || bad "legacy roots differ: $cd_"
# uid 10001 reads everything: a pod with the worker's security context and both volumes.
POD=mb-readcheck-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
img=$(KI get deploy media-batch-api -o jsonpath='{.spec.template.spec.containers[0].image}')
KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
SCRIPT='id -u; n=0; bad=0
for f in $(find /var/lib/streamscope/captures /var/lib/streamscope/uploads -type f); do n=$((n+1)); head -c1 "$f" >/dev/null 2>&1 || { bad=$((bad+1)); echo UNREADABLE $f; }; done
find /var/lib/streamscope/captures /var/lib/streamscope/uploads -type d \( ! -readable -o ! -executable \) | sed "s/^/NOACCESS /"
echo files=$n unreadable=$bad
find /var/lib/streamscope -xdev ! -readable 2>/dev/null | grep -v "^/var/lib/streamscope/\(config\|pq\|cache\|streamscope.db\)" | head -5 | sed "s/^/OTHER-UNREADABLE /"'
cmd=$(jq -Rn --arg c "$SCRIPT" '$c')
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
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      volumeMounts: [ { name: legacy, mountPath: /var/lib/streamscope, readOnly: true } ]
  volumes: [ { name: legacy, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } } ]
YAML
for ((i=0; i<90; i++)); do ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 1; done
out=$(KI logs "$POD" 2>&1); echo "$out" | tail -8
echo "$out" | grep -q '^10001$' && echo "$out" | grep -q 'unreadable=0' && ! echo "$out" | grep -q 'UNREADABLE\|NOACCESS' \
  && ok "uid 10001 reads every file under captures/ and uploads/ ($(echo "$out" | grep -o 'files=[0-9]*'))" \
  || bad "uid 10001 cannot read some media: set runAsUser: 0 in the chart values (documented fallback)"
echo "$out" | grep -q OTHER-UNREADABLE && echo "NOTE: other legacy-core-data paths are not readable by 10001 (expected: config, db)"
# Cache dirs start empty on both sides (the tests remove what they create).
finish
