#!/usr/bin/env bash
# 7.5/7.6 Resources, health and HPA:
#  - pods ready, no restarts, logs clean (the only tracebacks allowed are the monolith-parity ones: a JSON array/string body to DELETE /api/database)
#  - worker resource peaks from the cgroup (memory.peak, cpu.stat) for a 60 s 20 Mb/s capture (R3), the same x8 (8 min of content, 1.2 GB) and a long low-bitrate
#    file; throughput in MB/s vs the monolith on the same files; memory growth per minute of content; verdict on the 1 CPU / 1Gi request, 4Gi limit
#  - API pod peaks and HPA: scale up under a bounded in-cluster read load (<= LOAD_S s, <= 150 rps) and back down (stabilisation window; SKIP_HPA_DOWN=1 skips the wait)
#  - kernel log: no new apparmor signal denials of our workloads, no OOM kills
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; r1_ensure; r3_ensure; tools_start >/dev/null
LOAD_S="${LOAD_S:-150}"; W=$(mktemp -d); trap 'rm -rf "$W"; tools_stop; cleanup' EXIT
d0=$(denials); o0=$(oom_kills)
hpa() { KI get hpa ts-analysis-api -o jsonpath='{.status.currentReplicas}/{.status.desiredReplicas} cpu={.status.currentMetrics[0].resource.current.averageUtilization}%'; }
# ---- health ----
rdy=$(KI get deploy ts-analysis-api -o jsonpath='{.status.readyReplicas}/{.status.replicas}'); echo "  deployment ready: $rdy ($(hpa))"
[[ "${rdy%/*}" == "${rdy#*/}" && "${rdy%/*}" -ge 2 ]] && ok "API pods ready ($rdy)" || bad "API pods not all ready ($rdy)"
rs=$(KI get pods -l app.kubernetes.io/name=ts-analysis,app.kubernetes.io/component=api -o jsonpath='{range .items[*]}{.metadata.name}={.status.containerStatuses[0].restartCount} {end}'); echo "  restarts: $rs"
[[ "$(echo "$rs" | tr ' ' '\n' | awk -F= 'NF==2{s+=$2} END{print s+0}')" == 0 ]] && ok "no API container restarts" || bad "restarts: $rs"
echo "  PDB: $(KI get pdb ts-analysis-api -o jsonpath='{.status.currentHealthy}/{.spec.minAvailable} allowed={.status.disruptionsAllowed}')"
for p in $(api_pods); do
  KI logs "$p" --tail=-1 2>/dev/null > "$W/log"
  n=$(grep -cE '"level": *"error"' "$W/log"); t=$(grep -c 'Traceback' "$W/log"); w=$(grep -cE '"level": *"warning"' "$W/log")
  tb=$(grep -E '^[A-Za-z]*Error' "$W/log" | sort | uniq -c | tr '\n' ' ')
  [[ "$n" == 0 ]] && ok "$p: no error-level log lines ($w warnings, $t tracebacks: ${tb:-none})" || { bad "$p: $n error lines"; grep -E '"level": *"error"' "$W/log" | cut -c1-220 | sort | uniq -c | head -4; }
  [[ "$t" == 0 || -z "$(grep -E '^[A-Za-z]*Error' "$W/log" | grep -v "AttributeError: '\(list\|str\)' object has no attribute 'get'")" ]] && ok "$p: tracebacks are only the monolith-parity ones (JSON array/string body to DELETE /api/database: the handler thread dies and the connection drops, exactly as in legacy)" || { bad "$p: unexpected traceback"; grep -E '^[A-Za-z]*Error' "$W/log" | sort | uniq -c | head -3; }
done
wl=$(KI get pods -l app.kubernetes.io/component=worker,app.kubernetes.io/name=ts-analysis -o name 2>/dev/null); nw=0; for p in $wl; do nw=$((nw+1)); KI logs "$p" --tail=-1 2>/dev/null | grep -E 'Traceback|"level": *"error"' | head -2; done; echo "  finished worker pods kept by the Job TTL (600 s): $nw"
# ---- worker resource peaks ----
wait_idle 90 >/dev/null
KI exec deploy/legacy-core -c legacy-core -- sh -c "rm -f $UP/si6-r3x8.ts; i=0; while [ \$i -lt 8 ]; do cat $R3 >> $UP/si6-r3x8.ts; i=\$((i+1)); done; ls -l $UP/si6-r3x8.ts | awk '{print \$5}'" > "$W/r3x8.size"
R3X8="$UP/si6-r3x8.ts"
peaks() { # label path L-id-or-empty : run on P with a cgroup sampler, then on L; prints RESOURCES lines
  local label="$1" path="$2" smp id t0 t1 size
  smp="$W/smp.$label"; : > "$smp"; local sp; sp=$(pod_sampler "$smp" app.kubernetes.io/component=worker,app.kubernetes.io/name=ts-analysis 1)
  t0=$(now_s); id=$(analyze P "$path"); wait_analysis P "$id" 900; rc=$?; t1=$(now_s); sleep 2; kill $sp 2>/dev/null
  size=$(KI exec deploy/legacy-core -c legacy-core -- stat -c %s "$path")
  local sec; sec=$(awk -v a="$t0" -v b="$t1" 'BEGIN{printf "%.1f", b-a}')
  read -r _ pm pc < <(sample_peaks "$smp" | grep '^ALL')
  [[ $rc == 0 ]] && ok "$label: analysis complete" || bad "$label: analysis rc=$rc"
  echo "RESOURCES $label: $(awk -v s=$size 'BEGIN{printf "%.0f", s/1048576}') MB, end-to-end $sec s ($(awk -v s=$size -v d=$sec 'BEGIN{printf "%.1f", s/1048576/d}') MB/s), worker memory peak ${pm} MiB, cpu peak ${pc} cores"
  eval "PK_${label}_MEM=${pm:-0}; PK_${label}_CPU=${pc:-0}; PK_${label}_SEC=$sec; PK_${label}_SIZE=$size; PK_${label}_ID=$id"
  wait_idle 60 >/dev/null
}
peaks R3 "$R3"
peaks R3x8 "$R3X8"
peaks S1x48 "$PROGF"
lt=$(now_s); lid=$(analyze L "$R3X8"); wait_analysis L "$lid" 900; echo "RESOURCES monolith on R3x8: analysis took $(awk -v a="$lt" -v b="$(now_s)" 'BEGIN{printf "%.1f", b-a}') s in legacy-core (no pod start / queue wait)"
echo "  content: R3 60 s -> memory $PK_R3_MEM MiB; R3x8 480 s -> $PK_R3x8_MEM MiB; S1x48 1440 s -> $PK_S1x48_MEM MiB"
slope=$(awk -v a="$PK_R3_MEM" -v b="$PK_R3x8_MEM" 'BEGIN{printf "%.1f", (b-a)/7}'); hour=$(awk -v s="$slope" -v a="$PK_R3_MEM" 'BEGIN{printf "%.0f", a + s*59}')
echo "RESOURCES memory growth at 20 Mb/s: ~$slope MiB per minute of content -> ~$hour MiB for 1 h; the design estimated 200-400 MB per hour"
awk -v m="$PK_R3x8_MEM" 'BEGIN{exit !(m < 1024)}' && ok "worker memory peak ${PK_R3x8_MEM} MiB for 8 min / 1.2 GB of 20 Mb/s video is below the 1Gi request (limit 4Gi holds with large margin)" || bad "worker memory ${PK_R3x8_MEM} MiB exceeds the 1Gi request"
awk -v m="$PK_R3x8_MEM" -v h="$hour" 'BEGIN{exit !(h < 4096*0.8)}' && ok "extrapolated 1 h of 20 Mb/s content (~$hour MiB) fits the 4Gi limit with > 20% margin" || bad "1 h of content would need ~$hour MiB"
awk -v c="$PK_R3x8_CPU" 'BEGIN{exit !(c >= 0.7 && c <= 1.6)}' && ok "worker CPU peak ${PK_R3x8_CPU} cores: the analyser is single-threaded, the 1 CPU request matches (no CPU limit)" || bad "worker CPU peak ${PK_R3x8_CPU} cores (expected about 1)"
# ---- API peaks + HPA ----
cur=$(KI get hpa ts-analysis-api -o jsonpath='{.status.currentReplicas}')
if (( cur > 2 )); then echo "  HPA still above min ($cur): waiting for the scale-down before the load test (<= 12 min)"; for ((i=0; i<48; i++)); do [[ "$(KI get hpa ts-analysis-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && break; sleep 15; done; fi
[[ "$(KI get hpa ts-analysis-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && ok "HPA at minReplicas 2 before the load" || bad "HPA did not return to 2 replicas ($(hpa))"
rid=$(analyze P "$R1"); wait_analysis P "$rid"; lid1=$(curl -s "$L/api/analyses?limit=1" | jq -r '.[0].id')
PIN="http://ts-analysis-api.$ING_NS.svc.cluster.local"
SPEC=$(jq -cn --arg b "$PIN" --arg d "/api/analysis/$rid" --arg l "/api/analysis/17" --argjson t "$LOAD_S" '{base:$b,paths:[$d,$d,$l,"/api/analyses?limit=200",$d],threads:12,duration:$t,rps:150}')
echo "  load: <= 150 rps, 12 threads, ${LOAD_S}s of GET /api/analysis/<260 KB report> (+ list, + forwarded legacy detail), in-cluster, bounded"
asmp="$W/api.smp"; : > "$asmp"; sp=$(pod_sampler "$asmp" app.kubernetes.io/component=api,app.kubernetes.io/name=ts-analysis 3)
( KI exec -i "$TOOLS_POD" -- python - "$SPEC" < "$CDIR/loadgen.py" > "$W/load.json" 2>&1 ) & LP=$!
t0=$(date +%s); peak=2; up=0
while kill -0 $LP 2>/dev/null; do c=$(KI get hpa ts-analysis-api -o jsonpath='{.status.currentReplicas}'); (( c > peak )) && peak=$c; (( c >= 3 && up == 0 )) && { up=$(( $(date +%s) - t0 )); echo "    scaled to $c after $up s ($(hpa))"; }; sleep 10; done
wait $LP; kill $sp 2>/dev/null; echo "  load result: $(tail -1 "$W/load.json")  peak replicas $peak; hpa: $(hpa)"
[[ "$(tail -1 "$W/load.json" | jq -r '.errors')" == 0 ]] && ok "no failed request under the load ($(tail -1 "$W/load.json" | jq -c '{requests,codes,p50_ms,p95_ms}'))" || bad "failed requests under the load: $(tail -1 "$W/load.json" | cut -c1-300)"
(( peak >= 3 )) && ok "HPA scaled up under load: 2 -> $peak replicas (first >= 3 after ${up}s)" || bad "HPA did not scale up (peak $peak) under ${LOAD_S}s of 150 rps"
read -r _ am ac < <(sample_peaks "$asmp" | grep '^ALL'); echo "RESOURCES API pod under load: memory peak ${am} MiB (request 256Mi, limit 1Gi), cpu peak ${ac} cores (request 0.2)"
awk -v m="$am" 'BEGIN{exit !(m < 1024*0.8)}' && ok "API memory peak ${am} MiB stays below 80% of the 1Gi limit" || bad "API memory peak ${am} MiB"
for p in $(api_pods); do KI get pod "$p" -o jsonpath='{.metadata.name} ready={.status.containerStatuses[0].ready}{"\n"}'; done | grep -q 'ready=false' && bad "a pod is not ready after the scale-up" || ok "all API pods ready after the scale-up"
KI rollout status deploy/ts-analysis-api --timeout=120s >/dev/null; echo "  HPA events:"; KI describe hpa ts-analysis-api | sed -n '/^Events/,$p' | grep -E 'SuccessfulRescale' | tail -3 | cut -c1-200
if [[ "${SKIP_HPA_DOWN:-0}" == 1 ]]; then echo "SKIP: scale-down wait"; else
  echo "  waiting for the scale-down (HPA default stabilisation 300 s; <= 15 min)"; t1=$(date +%s); down=0
  for ((i=0; i<60; i++)); do [[ "$(KI get hpa ts-analysis-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && { down=1; break; }; sleep 15; done
  (( down )) && ok "HPA scaled back down to 2 $(( $(date +%s) - t1 )) s after the load ended" || bad "HPA still at $(hpa) 15 min after the load"
fi
p_pf_start; legacy_pf_start
# ---- kernel log ----
d1=$(denials); o1=$(oom_kills); echo "  AppArmor denials by op: $(denials_all_ops)"
if [[ -z "$d0" || -z "$d1" ]]; then echo "SKIP: cannot read the node kernel log over ssh"; elif (( d1 > d0 )); then bad "new AppArmor signal denials of our workloads ($d0 -> $d1)"; else ok "no new apparmor DENIED operation=signal lines of our workloads ($d0 -> $d1; Go-runtime signal=urg of coredns/nats excluded)"; fi
(( o1 <= o0 )) && ok "no new OOM kills in the kernel log ($o0 -> $o1)" || bad "OOM kills $o0 -> $o1"
echo "  node disk: $(node 'df -h / | tail -1' 2>/dev/null)"
KI exec deploy/legacy-core -c legacy-core -- rm -f "$R3X8"
finish
