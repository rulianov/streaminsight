#!/usr/bin/env bash
# 6.6 GATE: 10 GiB tus upload (deterministic non-sparse stream, 256 MiB PATCHes, analyze=false) with the serving pod SIGTERMed (kubectl delete pod) at ~3 GiB and
# SIGKILLed (sudo crictl stop --timeout 0 over the node SSH) at ~7 GiB; resume, exact size, sha256 of /api/capture/download == the client's, .staging empty, row
# complete, listed. Plus: a 90 s recording on hallmark during the upload on the 1 Gb/s NFS path (baseline recording first), node root disk delta, throughput, CPU.
# Env: SIZE_GIB (10), KILL1_GIB (3), KILL2_GIB (7), SEED, SKIP_BASELINE=1
source "$(dirname "$0")/common.sh"
tools_start || exit 1
SIZE_GIB=${SIZE_GIB:-10}; K1=${KILL1_GIB:-3}; K2=${KILL2_GIB:-7}; SEED=${SEED:-si5-seed-1}; NAME=si5-tus-10g.ts
SIZE=$((SIZE_GIB*1073741824)); LOG=/tmp/tus.log
trap 'for p in "${SAMPLER_PID:-}"; do [[ -n "$p" ]] && kill $p 2>/dev/null; done' EXIT
free0=$(root_free_mb); nic0=$(nic_bytes); echo "  node root free before: ${free0} MB"
# baseline recording (no upload) for the expected size
BSZ=${BSZ:-}; if [[ -n "${SKIP_BASELINE:-}" ]]; then BSZ=${BSZ:-225009680}; fi
if [[ -z "${SKIP_BASELINE:-}" ]]; then
  r=$(LX python -c "
import urllib.request,json
rq=urllib.request.Request('http://127.0.0.1:8080/api/capture',data=json.dumps({'stream_id':'hallmark','mode':'record','duration_s':90,'analyze':False,'meta':{'title':'baseline rec'}}).encode(),headers={'Content-Type':'application/json'})
print(json.load(urllib.request.urlopen(rq))['path'])")
  track_file "$r"; echo "  baseline recording $r (90 s, no upload)"
  sleep 96; BSZ=$(LX sh -c "stat -c %s $r"); st=$(rec_status); echo "  baseline size $BSZ bytes; $st" | cut -c1-300
fi
# client into the pod
cat "$CDIR/lib.py" "$CDIR/tus_client.py" | KI exec -i "$TOOLS" -- sh -c 'cat > /tmp/tusrun.py'
KI exec "$TOOLS" -- sh -c "rm -f $LOG; nohup python /tmp/tusrun.py http://media-catalog-api.$ING_NS.svc.cluster.local $SIZE $SEED $NAME 268435456 false > $LOG 2>&1 &"
SAMP=$(mktemp); SAMPLER_PID=$(cat_sampler "$SAMP" 3)
tl() { kx "$TOOLS" -- tail -n "${1:-1}" $LOG; }
lastsent() { kx "$TOOLS" -- sh -c "grep ' SENT \| PATCH start ' $LOG | tail -1 | awk '{if (\$2==\"SENT\") print \$3; else print \$4}'"; }
lastpod() { kx "$TOOLS" -- sh -c "grep 'PATCH start' $LOG | tail -1 | awk '{print \$5}'"; }
# wait for upload start (the client first computes the expected sha256)
for i in $(seq 120); do kx "$TOOLS" -- grep -q "CREATED" $LOG 2>/dev/null && break; sleep 2; done
T0=$(date +%s); REC_STARTED=""; K1DONE=""; K2DONE=""; REC=""
rs0=$(rec_status); nicU0=$(nic_bytes)
while :; do
  sleep 3
  if kx "$TOOLS" -- grep -q "VERIFY" $LOG; then break; fi
  (( $(date +%s) - T0 > 2700 )) && { bad "timeout (45 min) waiting for the upload"; break; }
  s=$(lastsent); s=${s:-0}
  if [[ -z "$REC_STARTED" && "$s" -ge $((1<<30)) ]]; then
    REC=$(LX python -c "
import urllib.request,json
rq=urllib.request.Request('http://127.0.0.1:8080/api/capture',data=json.dumps({'stream_id':'hallmark','mode':'record','duration_s':90,'analyze':False,'meta':{'title':'rec during upload'}}).encode(),headers={'Content-Type':'application/json'})
print(json.load(urllib.request.urlopen(rq))['path'])") && { REC_STARTED=$(date +%s); track_file "$REC"; echo "  [$((REC_STARTED-T0))s] 90 s recording started at ~$((s>>20)) MiB: $REC"; }
  fi
  if [[ -z "$K1DONE" && "$s" -ge $((K1<<30)) ]]; then
    pod=$(lastpod); K1DONE=$(date +%s); echo "  [$((K1DONE-T0))s] SIGTERM (kubectl delete pod) $pod at ~$((s>>20)) MiB"
    KI delete pod "$pod" --wait=false >/dev/null 2>&1
  fi
  if [[ -n "$K1DONE" && -z "$K2DONE" && "$s" -ge $((K2<<30)) ]]; then
    pod=$(lastpod); sb=$(node "sudo -n crictl pods --name $pod -q --state ready" | head -1)
    cid=$(node "sudo -n crictl ps -q --pod $sb --name media-catalog-api" | head -1)
    K2DONE=$(date +%s); echo "  [$((K2DONE-T0))s] SIGKILL (crictl stop --timeout 0) $pod container ${cid:0:12} at ~$((s>>20)) MiB"
    node "sudo -n crictl stop --timeout 0 $cid" >/dev/null 2>&1 || bad "crictl stop failed"
  fi
done
T1=$(date +%s)
nicU1=$(nic_bytes); kill $SAMPLER_PID 2>/dev/null
echo "---- client log (events) ----"; kx "$TOOLS" -- sh -c "grep -v ' SENT \| HEAD ' $LOG | cut -c1-260"
echo "---- HEAD/RESUME ----"; kx "$TOOLS" -- sh -c "grep 'RESUME\|ERR\|CONFLICT\| 423 ' $LOG | cut -c1-200"
[[ -n "$K1DONE" ]] && ok "SIGTERM delivered at ~${K1} GiB" || bad "SIGTERM point never reached"
[[ -n "$K2DONE" ]] && ok "SIGKILL delivered at ~${K2} GiB" || bad "SIGKILL point never reached"
ver=$(kx "$TOOLS" -- grep VERIFY $LOG)
[[ "$ver" == *EQUAL* ]] && ok "sha256 of GET /api/capture/download equals the client's (${ver##*sha256 })" || bad "checksum: $ver"
info=$(kx "$TOOLS" -- grep ' INFO ' $LOG | sed 's/^[0-9.]* INFO //')
echo "  upload info: $info"
echo "$info" | jq -e --argjson n $SIZE '.status=="complete" and .offset==$n and .length==$n and .error==null' >/dev/null && ok "upload row complete, offset == length == $SIZE" || bad "upload row: $info"
path=$(echo "$info" | jq -r .path); sz=$(LX sh -c "stat -c %s '$path'"); [[ "$sz" == "$SIZE" ]] && ok "final file is exactly $SIZE bytes on NFS" || bad "size $sz != $SIZE"
n=$(KI exec "$(cat_pods | head -1)" -c media-catalog-api -- sh -c 'ls -A /var/lib/streamscope/.staging | wc -l' | tr -d ' '); [[ "$n" == 0 ]] && ok ".staging is empty" || bad ".staging has $n entries"
free1=$(root_free_mb); d=$((free0-free1)); echo "  node root free after: ${free1} MB (delta ${d} MB)"; (( d < 200 && d > -2000 )) && ok "node root disk delta ${d} MB (< 200 MB)" || bad "root disk delta ${d} MB"
# resume timing: every RESUME gap
gaps=$(kx "$TOOLS" -- sh -c "grep ' RESUME ' $LOG | awk '{print \$4}'"); echo "  resume gaps (s): $(echo $gaps)"
mx=$(echo "$gaps" | sort -n | tail -1); [[ -z "$mx" ]] && echo "  (no interruption needed a resume)" || { awk -v m="$mx" 'BEGIN{exit !(m<=30)}' && ok "client got the stored offset and resumed within 30 s (max gap ${mx} s)" || bad "resume took ${mx} s"; }
n_err=$(kx "$TOOLS" -- sh -c "grep -c 'ERR PATCH' $LOG"); echo "  PATCH errors seen by the client: $n_err (SIGKILL expected to cause >= 1)"
(( n_err >= 1 )) && ok "the SIGKILL cut a PATCH in flight (client saw the error and resumed)" || echo "  NOTE: no PATCH was in flight when the container died"
# throughput and resources
dt=$((T1-T0)); echo "  upload wall time ${dt} s incl. kills = $((SIZE/dt/1000000)) MB/s average; NIC enp1s0f0 rx+tx bytes during run: $(( ($(echo $nicU1|awk '{print $1+$2}') - $(echo $nicU0|awk '{print $1+$2}'))/1000000 )) MB"
cat_peaks "$SAMP" | sed 's/^/  /'; rm -f "$SAMP"
# recording during the upload
if [[ -n "$REC" ]]; then
  sleep 5; RSZ=$(LX sh -c "stat -c %s $REC"); echo "  recording during upload: $RSZ bytes (baseline ${BSZ:-n/a})"; rs1=$(rec_status); echo "  status before: $rs0" | cut -c1-250; echo "  status after : $rs1" | cut -c1-250
  echo "$rs1$rs0" | grep -qi "disk too slow" && bad "recording hit 'disk too slow'" || ok "no 'disk too slow' in the recording status"
  if [[ -n "${BSZ:-}" ]]; then awk -v a="$RSZ" -v b="$BSZ" 'BEGIN{exit !(a>=0.97*b)}' && ok "recording during the upload has the expected size ($RSZ >= 97% of baseline $BSZ)" || bad "recording starved: $RSZ vs baseline $BSZ (consider CAT_UPLOAD_WRITE_MBPS=50)"; fi
  python3 - "$rs0" "$rs1" <<'PY' && ok "no new RTP loss / CC / sync errors on hallmark during the run" || bad "input drops changed: see status lines above"
import json, sys
a, b = json.loads(sys.argv[1]), json.loads(sys.argv[2])
sys.exit(0 if all(a[k] == b[k] for k in ("rtp_loss", "cc", "sync")) else 1)
PY
  LX sh -c "grep -c 'disk too slow' /proc/1/fd/1 2>/dev/null" >/dev/null 2>&1
  n=$(KI logs deploy/legacy-core -c legacy-core --since=40m 2>/dev/null | grep -ci "disk too slow"); [[ "$n" == 0 ]] && ok "legacy-core log: no 'disk too slow'" || bad "legacy-core logged 'disk too slow' $n times"
fi
echo "$path" > /tmp/si5-tus-path.txt
cr=$(KI get pods -l "$SEL_CAT" -o jsonpath='{range .items[*]}{.metadata.name}{" restarts="}{.status.containerStatuses[0].restartCount}{"\n"}{end}'); echo "$cr" | sed 's/^/  /'
finish
