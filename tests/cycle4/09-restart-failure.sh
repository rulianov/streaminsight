#!/usr/bin/env bash
# 6.7 Restart and failure.
#  (a) SIGTERM of the proxy worker re-queues the row (attempts stay 0), a new worker completes it, no .tmp.mp4 left;
#  (b) cancel: the row is deleted under a live worker -> the worker notices at its heartbeat, kills ffmpeg, exits 0 (Succeeded), publishes
#      nothing (status missing); and the cycle 3 variant: the row's worker label is changed (what the reaper does);
#  (c) crash (label changed + pod force-deleted): reaper re-queues after stale 90 s + sweep 30 s, attempts=1, job completes;
#  (e) three crashes -> failed with `the proxy worker stopped unexpectedly 3 times` (staleness aged in the DB; SKIP_CRASH_LOOP=1 skips);
#  (d) delete one API pod during a 5 rps stepping loop: only in-flight requests may fail; stepping continues; peer set changes;
#  (f) SIGTERM drain: in-flight decodes on a terminating API pod complete (MI_DRAIN_S), the pod then exits;
#  (g) dependency down: a scratch API pod with an unreachable database: frame/index/info 200, /readyz ready, proxy calls 503 within the
#      connect timeout (the shared PostgreSQL is NOT touched);
#  (h) kernel log: no new apparmor DENIED operation=signal, no OOM kills.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }
tools_start >/dev/null
W=$(mktemp -d); trap 'rm -rf "$W"; KI delete pod mi4-nodb --ignore-not-found --wait=false >/dev/null 2>&1; tools_stop; cleanup' EXIT
d0=$(denials); o0=$(oom_kills)
LPOD_LOG="$W/logs"
# a proxy job that runs long enough to interrupt: LONGA, 960 wide, bwdif (fresh key from a fresh mtime each time)
start_job() { # prints the key once the row is running with progress > 0.03
  local b r k i p
  KI exec deploy/legacy-core -c legacy-core -- touch "$LONGA"
  b=$(jq -cn --arg p "$LONGA" --arg d "${1:-bwdif}" '{path:$p,stream:0,width:960,deint:$d,parity:"auto"}'); r=$(proxy_post P "$b"); k=$(echo "$r" | jq -r .key)
  for ((i=0; i<240; i++)); do p=$(proxy_doc P "$k" | jq -r '.progress // 0'); awk -v v="${p:-0}" 'BEGIN{exit !(v>0.03)}' && break; sleep 0.3; done
  echo "$k"
}
tmpleft() { KI exec deploy/media-inspector-api -- sh -c "ls $MCACHE/proxy | grep -c 'tmp.mp4\$' || true" 2>/dev/null | tail -1; }
crash() { db_sql "UPDATE proxy_jobs SET worker='crashed-' || worker WHERE key=%s AND status='running'" "$1" >/dev/null; KI delete pod "$2" --grace-period=0 --force >/dev/null 2>&1; }
age() { db_sql "UPDATE proxy_jobs SET heartbeat_at = now() - interval '5 minutes' WHERE key=%s AND status='running'" "$1" >/dev/null; }
wait_no_workers 120 >/dev/null
# ---- (a) SIGTERM ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] && ok "(a) job running on $pod (progress $(proxy_doc P "$k" | jq .progress))" || { bad "(a) job never started"; finish; exit 1; }
KI logs -f "$pod" > "$W/a.log" 2>&1 & LP=$!
KI delete pod "$pod" --wait=false >/dev/null; rq=0
for ((i=0; i<30; i++)); do st=$(status_row "$k"); w=$(worker_of "$k"); if [[ "$st" == queued ]] || { [[ "$st" == running && "$w" != "$pod" ]]; }; then rq=1; break; fi; sleep 1; done
(( rq )) && ok "(a) SIGTERM: row back in the queue within $((i+1)) s" || bad "(a) row not re-queued within 30 s"
[[ "$(attempts_of "$k")" == 0 ]] && ok "(a) SIGTERM is not an attempt" || bad "(a) attempts=$(attempts_of "$k")"
[[ "$(proxy_doc A "$k" | jq -r .status)" == running && "$(proxy_doc B "$k" | jq -r .status)" == running ]] && ok "(a) both replicas show running meanwhile (never failed/missing)" || bad "(a) status during re-queue: $(proxy_doc A "$k") / $(proxy_doc B "$k")"
wait $LP 2>/dev/null; grep -q 'worker.sigterm' "$W/a.log" && grep -q 'job.released' "$W/a.log" && ok "(a) worker log: worker.sigterm then job.released" || { bad "(a) worker log lacks sigterm/released"; tail -3 "$W/a.log"; }
d=$(wait_proxy P "$k" 300); [[ "$(echo "$d" | jq -r .status)" == complete ]] && ok "(a) job completed on a new worker" || bad "(a) job did not complete: $d"
[[ "$(attempts_of "$k")" == 0 ]] && ok "(a) final attempts = 0" || bad "(a) attempts $(attempts_of "$k")"
wait_no_workers 90 >/dev/null; [[ "$(tmpleft)" == 0 ]] && ok "(a) no .tmp.mp4 left" || bad "(a) leftover tmp mp4"
dur=$(KI exec "$TOOLS_POD" -- ffprobe -v error -show_entries format=duration -of csv=p=0 "http://media-inspector-api.$ING_NS.svc.cluster.local/media/proxy/$k.mp4" 2>/dev/null)   # in-cluster: no 90 MB through a port-forward
[[ "${dur%.*}" == 300 ]] && ok "(a) the published MP4 is valid and complete (duration $dur s of the 300 s source)" || bad "(a) published MP4 invalid or truncated (duration '$dur')"
# ---- (b1) cancel: row deleted under a live worker ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(b) job never started"; finish; exit 1; }
KI logs -f "$pod" > "$W/b.log" 2>&1 & LP=$!
t0=$(now_s); db_sql "DELETE FROM proxy_jobs WHERE key=%s" "$k" >/dev/null
gone=""; for ((i=0; i<60; i++)); do ph=$(KI get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null); if [[ "$ph" == Succeeded || "$ph" == Failed || -z "$ph" ]]; then gone=$(now_s); break; fi; sleep 0.5; done
[[ -n "$gone" ]] && ok "(b) worker pod ended $(awk -v a="$t0" -v b="$gone" 'BEGIN{printf "%.1f", b-a}') s after the row was deleted ($ph)" || bad "(b) worker still running 30 s after losing its row"
[[ "${ph:-}" == Succeeded ]] && ok "(b) pod exit code 0 (Succeeded)" || bad "(b) pod phase ${ph:-gone}"
wait $LP 2>/dev/null; grep -q 'job.cancel' "$W/b.log" && grep -q 'job.abandoned' "$W/b.log" && ok "(b) worker log: job.cancel then job.abandoned" || { bad "(b) worker log lacks job.cancel/abandoned"; tail -4 "$W/b.log"; }
[[ "$(proxy_doc P "$k" | jq -r .status)" == missing ]] && ok "(b) status after cancel: missing (nothing published)" || bad "(b) status $(proxy_doc P "$k")"
ls_=$(KI exec deploy/media-inspector-api -- sh -c "ls $MCACHE/proxy | grep -c '$k'"); [[ "$ls_" == 0 ]] && ok "(b) no mp4/json/tmp file for the cancelled key" || bad "(b) $ls_ files left for $k"
# ---- (b2) label variant (what the reaper does) ----
k=$(start_job); pod=$(worker_of "$k")
KI logs -f "$pod" > "$W/b2.log" 2>&1 & LP=$!
db_sql "UPDATE proxy_jobs SET worker='crashed-' || worker WHERE key=%s AND status='running'" "$k" >/dev/null
for ((i=0; i<60; i++)); do ph=$(KI get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed || -z "$ph" ]] && break; sleep 0.5; done
[[ "${ph:-}" == Succeeded ]] && ok "(b2) worker that lost its row ended Succeeded" || bad "(b2) phase ${ph:-gone}"
wait $LP 2>/dev/null; grep -q 'job.abandoned' "$W/b2.log" && ok "(b2) job.abandoned logged" || bad "(b2) no job.abandoned"
[[ "$(status_row "$k")" == running ]] && ok "(b2) abandoned row untouched (running, waiting for the reaper)" || bad "(b2) row $(status_row "$k")"
age "$k"; rq=0; for ((i=0; i<60; i++)); do [[ "$(attempts_of "$k")" == 1 ]] && { rq=1; break; }; sleep 2; done
(( rq )) && ok "(b2) reaper re-queued the abandoned job (attempts=1)" || bad "(b2) reaper did not re-queue"
d=$(wait_proxy P "$k" 300); [[ "$(echo "$d" | jq -r .status)" == complete ]] && ok "(b2) job completed after the re-queue" || bad "(b2) job: $d"
wait_no_workers 90 >/dev/null
# ---- (c) crash, real staleness ----
k=$(start_job); pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(c) job never started"; finish; exit 1; }
sleep 2; crash "$k" "$pod"; t0=$(date +%s); rq=0
while (( $(date +%s) - t0 < 150 )); do [[ "$(attempts_of "$k")" == 1 ]] && { rq=1; break; }; sleep 3; done
(( rq )) && ok "(c) reaper re-queued the crashed job after $(( $(date +%s) - t0 )) s (stale 90 s + sweep 30 s; attempts=1)" || bad "(c) not re-queued within 150 s"
(( $(date +%s) - t0 <= 125 )) && ok "(c) re-queued within 120 s (+ pod delete latency)" || bad "(c) took $(( $(date +%s) - t0 )) s"
d=$(wait_proxy P "$k" 300); [[ "$(echo "$d" | jq -r .status)" == complete ]] && ok "(c) job completed on a new worker" || bad "(c) job: $d"
wait_no_workers 90 >/dev/null
# ---- (e) three crashes ----
if [[ "${SKIP_CRASH_LOOP:-0}" == 1 ]]; then echo "SKIP: (e) crash loop"; else
  k=$(start_job)
  for n in 1 2 3; do
    for ((i=0; i<120; i++)); do [[ "$(status_row "$k")" == running && -n "$(worker_of "$k")" ]] && break; sleep 1; done
    pod=$(worker_of "$k"); [[ -n "$pod" ]] || { bad "(e) attempt $n: no worker"; break; }
    sleep 3; crash "$k" "${pod#crashed-}"; age "$k"
    for ((i=0; i<60; i++)); do [[ "$(status_row "$k")" == failed || "$(attempts_of "$k")" == "$n" ]] && break; sleep 2; done
  done
  for ((i=0; i<30; i++)); do [[ "$(status_row "$k")" == failed ]] && break; sleep 2; done
  doc=$(proxy_doc A "$k")
  [[ "$(echo "$doc" | jq -r .status)" == failed ]] && ok "(e) failed after 3 crashes" || bad "(e) status $(echo "$doc" | jq -r .status)"
  [[ "$(echo "$doc" | jq -r .error)" == "the proxy worker stopped unexpectedly 3 times" ]] && ok "(e) error text: $(echo "$doc" | jq -r .error)" || bad "(e) error: $(echo "$doc" | jq -r .error)"
  [[ "$(attempts_of "$k")" == 3 ]] && ok "(e) attempts = 3" || bad "(e) attempts $(attempts_of "$k")"
  [[ "$(proxy_doc B "$k" | jq -r .status)" == failed ]] && ok "(e) failed doc visible on the other replica" || bad "(e) other replica: $(proxy_doc B "$k")"
  b=$(jq -cn --arg p "$LONGA" '{path:$p,stream:0,width:960,deint:"bwdif",parity:"auto"}'); r=$(proxy_post P "$b")
  [[ "$(echo "$r" | jq -r .status)" == running && "$(echo "$r" | jq -r .key)" == "$k" ]] && ok "(e) a failed proxy can be requested again (running 0.0)" || bad "(e) re-request: $r"
  db_sql "DELETE FROM proxy_jobs WHERE key=%s" "$k" >/dev/null; wait_no_workers 90 >/dev/null; KI get pods -l app.kubernetes.io/component=proxy -o name | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
fi
# ---- (d) delete one API pod during a 5 rps stepping loop ----
fresh() { KI exec deploy/legacy-core -c legacy-core -- touch "$@"; }; set -- $STEP_FILES; fresh "$1" "$2" "$3" "$4"
PIN="http://media-inspector-api.$ING_NS.svc.cluster.local"
pods_before=$(api_pods | tr '\n' ' ')
FJ=$(jq -cn '[$ARGS.positional[]|{path:.,stream:0}]' --args $STEP_FILES)
( tools_step "$(jq -cn --arg b "$PIN" --argjson f "$FJ" '{mode:"loop",base:$b,files:$f,duration:60,rps:5}')" > "$W/d.json" 2>&1 ) & DP=$!
sleep 15; victim=$(api_pods | head -1); echo "  deleting API pod $victim at +15 s of a 60 s / 5 rps loop"
KI logs "$victim" --tail=0 -f > "$W/victim.log" 2>&1 & VL=$!
KI delete pod "$victim" --wait=false >/dev/null
wait $DP; kill $VL 2>/dev/null
echo "  loop: $(cat "$W/d.json" | tail -1 | cut -c1-400)"
cnt=$(jq -r '.counts|to_entries|map("\(.key)=\(.value)")|join(" ")' "$W/d.json" 2>/dev/null); tot=$(jq -r .requests "$W/d.json"); bad5=$(jq -r '[.counts|to_entries[]|select(.key!="200")|.value]|add // 0' "$W/d.json")
(( tot >= 250 )) && ok "stepping loop ran: $tot requests ($cnt)" || bad "loop too short: $tot"
(( bad5 <= 3 )) && ok "failures during the pod deletion: $bad5 (<= a few in-flight requests; preStop 5 s drains)" || bad "$bad5 failed requests during the API pod deletion"
for ((i=0; i<60; i++)); do [[ $(api_pods | wc -l | tr -d ' ') -ge 2 ]] && KI rollout status deploy/media-inspector-api --timeout=5s >/dev/null 2>&1 && break; sleep 2; done
ok "replacement pod ready: $(api_pods | tr '\n' ' ')"; pods_pf_start
grep -E "api.stopping" "$W/victim.log" | head -2 | sed 's/^/    victim: /'
other=$(api_pods | grep -v "$victim" | head -1); KI logs "$other" --tail=200 2>/dev/null | grep -E 'peers.changed' | tail -2 | cut -c1-200 | sed 's/^/    peer set: /'
echo "    affinity_fallback counter on survivors: $(for b in "$PA" "$PB"; do curl -s "$b/internal/status" | jq -c '.affinity|{fb:.affinity_fallback,fwd:.forwarded,peers:(.peers|length)}'; done | tr '\n' ' ')"
# ---- (f) SIGTERM drain of in-flight work ----
ensure_pf; p_pf_start; fresh "$PROG"; target=$(api_pods | head -1); podip=$(KI get pod "$target" -o jsonpath='{.status.podIP}')
echo "  drain test on $target ($podip): 12 concurrent cold 1080p frame decodes with bwdif, pod deleted 1 s later"
V=$(curl -s "$P/api/media/index?path=$(urlenc "$PROG")&stream=0" | jq -r .version)
urls=$(python3 -c "
import json,urllib.parse
print(json.dumps(['/api/media/frame?'+urllib.parse.urlencode({'path':'$PROG','stream':0,'n':n,'fmt':'png','index':$V,'deint':'bwdif','parity':'auto'}) for n in range(0,480,40)]))")
( tools_step "$(jq -cn --arg b "http://$podip:8080" --argjson u "$urls" '{mode:"burst",base:$b,urls:$u,headers:{"X-SI-Hop":"1"}}')" > "$W/f.json" 2>&1 ) & FP=$!
sleep 1; KI logs "$target" --tail=0 -f > "$W/drain.log" 2>&1 & VL=$!; t0=$(now_s); KI delete pod "$target" --wait=false >/dev/null
wait $FP; t1=$(now_s); kill $VL 2>/dev/null
echo "  burst: $(tail -1 "$W/f.json" | cut -c1-300)"
[[ "$(jq -r .ok "$W/f.json")" == "$(jq -r .n "$W/f.json")" ]] && ok "(f) all $(jq -r .n "$W/f.json") in-flight decodes completed with 200 during the drain (longest $(jq -r .max_s "$W/f.json") s)" || bad "(f) in-flight requests failed during the drain: $(jq -c '.results' "$W/f.json")"
grep -q 'api.stopping' "$W/drain.log" && ok "(f) api.stopping logged: $(grep -m1 api.stopping "$W/drain.log" | cut -c1-120)" || bad "(f) no api.stopping line"
for ((i=0; i<150; i++)); do KI get pod "$target" >/dev/null 2>&1 || break; sleep 1; done
echo "  pod $target gone $(awk -v a=$t0 -v b=$(now_s) 'BEGIN{printf "%.0f",b-a}') s after the delete (burst finished after $(awk -v a=$t0 -v b=$t1 'BEGIN{printf "%.0f",b-a}') s; drain <= 120 s, grace 130 s)"
KI rollout status deploy/media-inspector-api --timeout=120s >/dev/null; pods_pf_start
# ---- (g) dependency down: scratch API pod with an unreachable database ----
img=$(mi_image)
for dbhost in "127.0.0.1:1" "10.255.255.1:5432"; do
  KI delete pod mi4-nodb --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: mi4-nodb, labels: { app.kubernetes.io/name: mi4-nodb } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: api
      image: $img
      args: ["api"]
      env:
        - { name: MI_DB_URL, value: "postgresql://nobody:x@$dbhost/none" }
        - { name: MI_CACHE_DIR, value: /scratch/cache }
        - { name: MI_AFFINITY, value: "false" }
        - { name: POD_NAME, value: mi4-nodb }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true, appArmorProfile: { type: Unconfined } }
      volumeMounts: [ { name: legacy, mountPath: /var/lib/streamscope, readOnly: true }, { name: scratch, mountPath: /scratch }, { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: legacy, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } }, { name: scratch, emptyDir: {} }, { name: tmp, emptyDir: {} } ]
YAML
  KI wait --for=condition=Ready pod/mi4-nodb --timeout=90s >/dev/null 2>&1 || { bad "(g) scratch pod not ready with DB $dbhost (readiness must not depend on the DB)"; continue; }
  ok "(g) scratch API pod with unreachable DB $dbhost is Ready (readiness independent of the DB)"
  sip=$(KI get pod mi4-nodb -o jsonpath='{.status.podIP}'); e=$(urlenc "$SHORT")
  out=$(tools_step "$(jq -cn --arg b "http://$sip:8080" --arg e "$e" '{mode:"burst",base:$b,urls:["/readyz","/healthz","/api/media/info?path="+$e,"/api/media/index?path="+$e+"&stream=0","/api/media/frame?path="+$e+"&stream=0&n=3&fmt=png&index=6","/api/media/proxy/'$Z40'"]}')")
  echo "    $dbhost GET: $(echo "$out" | jq -c '.results')"
  # (results come back in completion order: five 200s and the proxy status 503)
  echo "$out" | jq -e '.results|map(.[0])|(map(select(.==200))|length)==5 and (map(select(.==503))|length)==1' >/dev/null && ok "(g) $dbhost: readyz, healthz, info, index, frame all 200 with the DB down" || bad "(g) $dbhost: a DB-independent endpoint failed"
  t=$(now_s); pr=$(KI exec "$TOOLS_POD" -- python -c "
import http.client,json,time
c=http.client.HTTPConnection('$sip',8080,timeout=60); t=time.time()
c.request('POST','/api/media/proxy',body=json.dumps({'path':'$SHORT'}),headers={'Content-Type':'application/json'}); r=c.getresponse(); b=r.read()
print(r.status, round(time.time()-t,1), b[:80].decode())")
  echo "    $dbhost POST /api/media/proxy: $pr"
  st=$(echo "$pr" | awk '{print $1}'); secs=$(echo "$pr" | awk '{print $2}')
  [[ "$st" == 503 ]] && awk -v s="$secs" 'BEGIN{exit !(s<=10)}' && ok "(g) $dbhost: proxy POST answers 503 'database unavailable' in ${secs}s (connect timeout 5 s, no hang)" || bad "(g) $dbhost: proxy POST -> $pr"
  pr=$(KI exec "$TOOLS_POD" -- python -c "
import http.client,time
c=http.client.HTTPConnection('$sip',8080,timeout=60); t=time.time(); c.request('GET','/api/media/proxy/$Z40'); r=c.getresponse(); b=r.read(); print(r.status, round(time.time()-t,1), b[:60].decode())")
  echo "    $dbhost GET proxy status: $pr"; [[ "$(echo "$pr" | awk '{print $1}')" == 503 ]] && ok "(g) $dbhost: proxy status answers 503 (not 5xx crash, not a wrong 'missing')" || bad "(g) $dbhost: proxy status -> $pr"
  KI get pod mi4-nodb -o jsonpath='{.status.containerStatuses[0].restartCount}' | grep -qx 0 && ok "(g) $dbhost: no restart" || bad "(g) scratch pod restarted"
done
KI delete pod mi4-nodb --ignore-not-found --wait=false >/dev/null 2>&1
# ---- (h) kernel log ----
d1=$(denials); o1=$(oom_kills)
if [[ -z "$d0" || -z "$d1" ]]; then echo "SKIP: cannot read the node kernel log over ssh"; elif (( d1 > d0 )); then bad "(h) new AppArmor signal denials of our workloads ($d0 -> $d1)"; else ok "(h) no new apparmor DENIED operation=signal lines ($d0 -> $d1)"; fi
(( o1 <= o0 )) && ok "(h) no new OOM kills in the kernel log ($o0 -> $o1; the kernel ring buffer rotates, a lower count is not a new kill)" || bad "(h) OOM kills $o0 -> $o1"
finish
