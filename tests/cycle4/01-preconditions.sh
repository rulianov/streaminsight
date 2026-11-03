#!/usr/bin/env bash
# 6.0 Preconditions: identical tool binaries / pinned libraries / decoder revision digest (legacy-core, both API pods, the proxy
# worker), mount layout (NFS + ext4 emptyDir over cache/frames, frames/ on the share empty), uid 10001 read access to media and
# write access to index/ hdr/ proxy/ (as the ProxyWORKER pod spec: derived from the live ScaledJob), media_dirs coverage.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
sums() { KI exec "$@" -- sh -c 'for t in ffmpeg ffprobe; do p=$(command -v $t) || { echo "$t MISSING"; continue; }; echo "$t $(sha256sum "$p" | cut -c1-64)"; done' 2>/dev/null; }
a=$(sums deploy/legacy-core -c legacy-core)
PODS=($(api_pods))
[[ ${#PODS[@]} -ge 2 ]] && ok "${#PODS[@]} API pods running (${PODS[*]})" || bad "fewer than 2 API pods"
for p in "${PODS[@]}"; do b=$(sums "pod/$p"); [[ -n "$a" && "$a" == "$b" && "$a" != *MISSING* ]] && ok "ffmpeg/ffprobe sha256 equal: legacy-core == $p" || { bad "tool binaries differ on $p"; diff <(echo "$a") <(echo "$b"); }; done
pins() { KI exec "$@" -- pip freeze 2>/dev/null | grep -iE '^(numpy|psutil|defusedxml|srt)==' | sort; }
a=$(pins deploy/legacy-core -c legacy-core); b=$(pins "pod/${PODS[0]}")
[[ -n "$a" && "$a" == "$b" ]] && ok "library pins equal ($(echo $a | tr '\n' ' '))" || { bad "library pins differ"; diff <(echo "$a") <(echo "$b"); }
pyh() { KI exec "$@" -- sh -c 'cd "$(python -c "import streamscope,os;print(os.path.dirname(streamscope.__file__))")" && sha256sum media.py app.py monitor.py worker.py | sha256sum | cut -c1-16'; }
[[ "$(pyh deploy/legacy-core -c legacy-core 2>/dev/null)" == "$(pyh "pod/${PODS[0]}")" ]] && ok "streamscope media/app/monitor/worker modules identical to legacy-core" || bad "streamscope modules differ"
# decoder revision digest: legacy-core computed with the service's own expression, every API pod via /internal/status
DIG='import hashlib,json
from streamscope import media
r=media._decoder_revision(); print(hashlib.sha256(json.dumps(r,default=str).encode()).hexdigest()[:16])'
dl=$(KI exec deploy/legacy-core -c legacy-core -- python -c "$DIG" 2>/dev/null)
da=$(curl -s "$PA/internal/status" | jq -r .decoder_revision.digest); db=$(curl -s "$PB/internal/status" | jq -r .decoder_revision.digest)
pods_pf_start && { da=$(curl -s "$PA/internal/status" | jq -r .decoder_revision.digest); db=$(curl -s "$PB/internal/status" | jq -r .decoder_revision.digest); }
[[ -n "$dl" && "$dl" == "$da" && "$da" == "$db" ]] && ok "decoder_revision digest equal: legacy-core $dl == $PODA $da == $PODB $db" || bad "decoder digests differ: legacy=$dl $PODA=$da $PODB=$db"
echo "  decode_threads: legacy=$(KI exec deploy/legacy-core -c legacy-core -- python -c 'from streamscope import media;print(media.DECODE_THREADS)') api=$(curl -s "$PA/internal/status" | jq -r .decoder_revision.decode_threads)"
# mounts in an API pod
for p in "${PODS[@]}"; do
  m=$(KI exec "pod/$p" -- sh -c "grep -E ' $MCACHE/frames | /var/lib/media-inspector | /var/lib/streamscope ' /proc/mounts | cut -d' ' -f1,2,3,4 | cut -c1-100")
  echo "$m" | grep -q "^[0-9.]*:.* /var/lib/media-inspector nfs4 rw" && echo "$m" | grep -q " $MCACHE/frames ext4 rw" && ok "$p: NFS at /var/lib/media-inspector and ext4 emptyDir at cache/frames" || { bad "$p: mount layout wrong"; echo "$m"; }
  echo "$m" | grep -q " /var/lib/streamscope nfs4 ro" && ok "$p: si-media mounted read-only (Step A)" || bad "$p: legacy mount not read-only"
done
# uid 10001 can write in the API pod and read media; cannot write the media mount
out=$(KI exec "pod/${PODS[0]}" -- sh -c "id -u; for d in index hdr proxy frames; do t=$MCACHE/\$d/.w\$\$; touch \$t && rm \$t || echo NOWRITE \$d; done; touch $UP/.x 2>&1 | head -1; n=0; for f in $UP/si4-*; do head -c1 \$f >/dev/null || echo UNREADABLE \$f; n=\$((n+1)); done; echo files=\$n")
echo "$out" | grep -q '^10001$' && ! echo "$out" | grep -q NOWRITE && ok "API pod uid 10001 writes index/ hdr/ proxy/ frames/" || { bad "API pod cannot write a cache dir"; echo "$out"; }
echo "$out" | grep -qi 'read-only' && ok "media mount is read-only for the service" || bad "media mount writable? $out"
echo "$out" | grep -q UNREADABLE && bad "uid 10001 cannot read some media" || ok "uid 10001 reads the test media ($(echo "$out" | grep -o 'files=[0-9]*'))"
# The proxy WORKER pod spec (from the live ScaledJob): uid, volumes, write access to proxy/ index/ hdr/, empty frames/ on the share
POD=mi4-workercheck-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
KI get scaledjob media-inspector-proxy -o json | jq --arg n "$POD" --arg c "
id -u
for d in index hdr proxy; do t=$MCACHE/\$d/.worker-w\$\$; touch \$t && echo x > \$t && rm \$t && echo WRITE-OK \$d || echo NOWRITE \$d; done
echo FRAMES-ENTRIES \$(ls -A $MCACHE/frames | wc -l)
ls -ld $MCACHE $MCACHE/proxy | cut -c1-40
touch $UP/.x 2>&1 | head -1
python -c 'import sys,json;from media_inspector.adapters import decoder_revision as d;print(\"DIGEST\", d()[\"digest\"])'
" '{apiVersion:"v1",kind:"Pod",metadata:{name:$n},spec:(.spec.jobTargetRef.template.spec | .containers[0].args=null | .containers[0].command=["sh","-c",$c] | del(.containers[0].resources.requests.cpu) | .containers[0].env |= map(select(.name!="MI_DB_URL")))}' | KI apply -f - >/dev/null
for ((i=0; i<90; i++)); do ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 1; done
out=$(KI logs "$POD" 2>&1); echo "$out" | sed 's/^/    /'
echo "$out" | grep -q '^10001$' && [[ $(echo "$out" | grep -c 'WRITE-OK') == 3 ]] && ok "proxy worker pod spec: uid 10001 writes index/ hdr/ proxy/ on the NFS share" || bad "proxy worker pod cannot write the cache dirs"
echo "$out" | grep -q 'FRAMES-ENTRIES 0' && ok "cache/frames on the NFS share is empty (frames live on the emptyDir)" || bad "frames/ on the share is not empty"
echo "$out" | grep -qi 'read-only' && ok "worker: media mount read-only" || bad "worker: media mount writable"
dw=$(echo "$out" | awk '/^DIGEST/{print $2}'); [[ -n "$dw" && "$dw" == "$dl" ]] && ok "worker-spec pod decoder digest equals legacy-core ($dw)" || bad "worker digest $dw != $dl"
KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1
md=$(KI exec deploy/legacy-core -c legacy-core -- python -c "import json;print(json.dumps(json.load(open('/var/lib/streamscope/config/config.json')).get('media_dirs')))" 2>/dev/null)
[[ "$md" == "[]" ]] && ok "staging media_dirs = [] (covered by MI_MEDIA_ROOTS)" || bad "staging media_dirs=$md is not covered by mediaRoots"
n=$(KI get pods -l app.kubernetes.io/name=media-inspector -o jsonpath='{range .items[*]}{.status.containerStatuses[*].restartCount}{"\n"}{end}' | awk '{s+=$1} END{print s+0}'); [[ "$n" == 0 ]] && ok "no container restarts" || bad "$n restarts"
finish
