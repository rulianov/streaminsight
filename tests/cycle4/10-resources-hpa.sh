#!/usr/bin/env bash
# 6.6 HPA + resources + health: pods ready, no restarts, logs clean (API and finished proxy worker pods), PDB, memory / CPU against the
# limits, HPA scale up under bounded cold-stepping load (4 clients, <= LOAD_S seconds, staging only) and back down after the
# stabilisation window (600 s; SKIP_HPA_DOWN=1 skips the wait), AppArmor / OOM kernel log, node disk.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }
tools_start >/dev/null; LOAD_S="${LOAD_S:-240}"
W=$(mktemp -d); trap 'rm -rf "$W"; tools_stop; cleanup' EXIT
d0=$(denials); o0=$(oom_kills)
hpa() { KI get hpa media-inspector-api -o jsonpath='{.status.currentReplicas}/{.status.desiredReplicas} cpu={.status.currentMetrics[0].resource.current.averageUtilization}%'; }
# ---- health ----
rdy=$(KI get deploy media-inspector-api -o jsonpath='{.status.readyReplicas}/{.status.replicas}'); echo "  deployment ready: $rdy ($(hpa))"
[[ "${rdy%/*}" == "${rdy#*/}" && "${rdy%/*}" -ge 2 ]] && ok "API pods ready ($rdy)" || bad "API pods not all ready ($rdy)"
rs=$(KI get pods -l app.kubernetes.io/name=media-inspector -o jsonpath='{range .items[*]}{.metadata.name}={.status.containerStatuses[0].restartCount} {end}'); echo "  restarts: $rs"
[[ "$(echo "$rs" | tr ' ' '\n' | awk -F= 'NF==2{s+=$2} END{print s+0}')" == 0 ]] && ok "no container restarts" || bad "restarts: $rs"
pdb=$(KI get pdb media-inspector-api -o jsonpath='{.status.currentHealthy}/{.spec.minAvailable} allowed={.status.disruptionsAllowed}'); echo "  PDB: $pdb"
for p in $(api_pods); do
  n=$(KI logs "$p" -c media-inspector-api --tail=-1 2>/dev/null | grep -E 'Traceback|"level": *"error"|"level":"error"' | grep -vc '"event": "proxy.failed".*worker stopped unexpectedly, attempts used up'); w=$(KI logs "$p" -c media-inspector-api --tail=-1 2>/dev/null | grep -cE '"level": *"warning"|"level":"warning"')
  # proxy.failed "worker stopped unexpectedly, attempts used up" is the reaper's designed error line for the crash loop that 09 (e)
  # provokes on purpose (any replica may run the reaper); it is not counted here (cycle 4 fix: the check was order/luck dependent).
  [[ "$n" == 0 ]] && ok "$p: log clean (0 errors/tracebacks, $w warnings)" || { bad "$p: $n error lines in the log"; KI logs "$p" -c media-inspector-api --tail=-1 | grep -E 'Traceback|"level": *"error"|"level":"error"' | sort | uniq -c | sort -rn | head -5 | cut -c1-220; }
done
wl=$(KI get pods -l app.kubernetes.io/component=proxy -o name 2>/dev/null); nw=0; for p in $wl; do nw=$((nw+1)); KI logs "$p" --tail=-1 2>/dev/null | grep -E 'Traceback|"level": *"error"' | head -3; done; echo "  finished proxy worker pods kept by Job TTL: $nw"
# ---- memory and cpu snapshot ----
echo "  kubectl top: $(K -n "$ING_NS" top pod --no-headers 2>/dev/null | awk '$1 ~ /media-inspector/ {printf "%s %s %s | ", $1,$2,$3}')"
for p in $(api_pods); do mem=$(KI exec "pod/$p" -- sh -c 'cat /sys/fs/cgroup/memory.peak 2>/dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2>/dev/null'); echo "    $p memory.peak $((${mem:-0}/1048576)) MiB (limit 6144 MiB)"; [[ ${mem:-0} -lt $((6144*1048576*8/10)) ]] && ok "$p: peak memory below 80% of the 6Gi limit" || bad "$p: peak memory near the limit"; done
# ---- HPA ----
cur=$(KI get hpa media-inspector-api -o jsonpath='{.status.currentReplicas}'); echo "  HPA now $(hpa)"
echo "  HPA events:"; KI describe hpa media-inspector-api | sed -n '/^Events/,$p' | grep -E 'SuccessfulRescale' | tail -4 | cut -c1-200
if (( cur > 2 )); then echo "  HPA is still above min ($cur): waiting for the earlier scale-down before the load test (<= 12 min)"; for ((i=0; i<48; i++)); do [[ "$(KI get hpa media-inspector-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && break; sleep 15; done; fi
[[ "$(KI get hpa media-inspector-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && ok "HPA at minReplicas 2 before the load" || bad "HPA did not return to 2 replicas ($(hpa))"
PIN="http://media-inspector-api.$ING_NS.svc.cluster.local"
set -- $STEP_FILES; KI exec deploy/legacy-core -c legacy-core -- touch "$PROG" "$INT" "$LONGA" "$LONGB"
FJ=$(jq -cn '[$ARGS.positional[]|{path:.,stream:0}]' --args "$PROG" "$INT" "$PROG" "$INT")
echo "  load: 4 clients step cold through the 1080p files with bwdif for $LOAD_S s (bounded)"
( tools_step "$(jq -cn --arg b "$PIN" --argjson f "$FJ" --argjson d "$LOAD_S" '{mode:"cold",base:$b,files:$f,clients:4,duration:$d,deint:"bwdif"}')" > "$W/load.json" 2>&1 ) & LP=$!
t0=$(date +%s); peak=2; up=0
while kill -0 $LP 2>/dev/null; do c=$(KI get hpa media-inspector-api -o jsonpath='{.status.currentReplicas}'); (( c > peak )) && peak=$c; (( c >= 3 && up == 0 )) && { up=$(( $(date +%s) - t0 )); echo "    scaled to $c after $up s ($(hpa))"; }; sleep 10; done
wait $LP; echo "  load result: $(tail -1 "$W/load.json")  peak replicas $peak; hpa: $(hpa)"
[[ "$(tail -1 "$W/load.json" | jq -r '.errors')" == 0 ]] && ok "no failed request under the load ($(tail -1 "$W/load.json" | jq -c '{requests,codes}'))" || bad "failed requests under the load: $(tail -1 "$W/load.json" | cut -c1-300)"
(( peak >= 3 )) && ok "HPA scaled up under load: 2 -> $peak replicas (first >= 3 after ${up}s)" || bad "HPA did not scale up (peak $peak) under $LOAD_S s of 4-client cold stepping"
for p in $(api_pods); do KI get pod "$p" -o jsonpath='{.metadata.name} ready={.status.containerStatuses[0].ready}{"\n"}'; done | grep -q 'ready=false' && bad "a pod is not ready after the scale-up" || ok "all pods ready after the scale-up"
if [[ "${SKIP_HPA_DOWN:-0}" == 1 ]]; then echo "SKIP: scale-down wait"; else
  echo "  waiting for the scale-down (stabilisation window 600 s; <= 16 min)"; t1=$(date +%s); down=0
  for ((i=0; i<64; i++)); do [[ "$(KI get hpa media-inspector-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && { down=1; break; }; sleep 15; done
  (( down )) && ok "HPA scaled back down to 2 $(( $(date +%s) - t1 )) s after the load ended (window 600 s)" || bad "HPA still at $(hpa) 16 min after the load"
fi
pods_pf_start; KI rollout status deploy/media-inspector-api --timeout=120s >/dev/null
# ---- kernel log, disk ----
d1=$(denials); o1=$(oom_kills); echo "  AppArmor denials by op: $(denials_all_ops)"
if [[ -z "$d0" || -z "$d1" ]]; then echo "SKIP: cannot read the node kernel log over ssh"; elif (( d1 > d0 )); then bad "new AppArmor signal denials ($d0 -> $d1)"; else ok "no new apparmor DENIED operation=signal lines ($d0 -> $d1)"; fi
(( o1 <= o0 )) && ok "no new OOM kills in the kernel log ($o0 -> $o1; the ring buffer rotates, a lower count is not a new kill)" || bad "OOM kills $o0 -> $o1"
echo "  node disk: $(node 'df -h / | tail -1' 2>/dev/null)"
for p in $(api_pods); do echo "    $p: frames $(KI exec "pod/$p" -- sh -c "du -sm $MCACHE/frames | cut -f1") MiB, /tmp $(KI exec "pod/$p" -- sh -c 'du -sm /tmp | cut -f1') MiB"; done
echo "  NFS PVC usage: $(KI exec deploy/media-inspector-api -- sh -c "df -h /var/lib/media-inspector | tail -1")"
finish
