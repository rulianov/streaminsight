#!/usr/bin/env bash
# 6.5 Frame cache and latency, measured from an in-cluster pod against the Services directly (no port-forward noise), P again via the
# gateway. (1) hit rate with 2 replicas + affinity on: fresh file, step n=0..239 sequentially (PNG then JPG), P >= 90%; 4 files in
# parallel: both pods serve, forwarded > 0. (2) the same with affinity.enabled=false (record only). (3) warm p95: 3 shuffled passes,
# 1 and 4 clients; p95(P) <= 1.5 x p95(L); gateway figure recorded; if it misses: JPG-only comparison (body size) and numbers for the
# design's fallback, NO silent architecture change. (4) cold step latency p50/p95 (record). (5) emptyDir stays <= 2.1 GiB.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
# The gates assume the 2 baseline replicas. Earlier checks (05/07 load) can leave the HPA at 3-4 until its 600 s scale-down window
# passes (cycle 4 fix: wait for it instead of failing "peer set incomplete" on an environmental transient).
for ((w=0; w<200; w++)); do n=$(api_pods | wc -l | tr -d ' '); [[ "$n" == 2 ]] && KI rollout status deploy/media-inspector-api --timeout=5s >/dev/null 2>&1 && break; (( w == 0 )) && echo "  waiting for the HPA to return to 2 replicas (now $n)"; sleep 5; done
echo "  api replicas: $(api_pods | wc -l | tr -d ' ')"
pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }
tools_start && ok "in-cluster tools pod ready" || { bad "tools pod"; finish; exit 1; }
LIN="http://legacy-core.$ING_NS.svc.cluster.local"; PIN="http://media-inspector-api.$ING_NS.svc.cluster.local"; GIN="http://traefik.kube-system.svc.cluster.local"
N=239; NS=$(python3 -c "print(list(range(0,$N+1)))")
AFF_RESTORE=0
restore_aff() { if [[ "$AFF_RESTORE" == 1 ]]; then echo "restoring affinity.enabled=true"; HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-inspector" --reset-then-reuse-values --set affinity.enabled=true --wait --timeout 300s >/dev/null 2>&1 && AFF_RESTORE=0; fi; tools_stop; cleanup; }
trap restore_aff EXIT
S1=${STEP_FILES%% *}; set -- $STEP_FILES; S2=$2; S3=$3; S4=$4
fresh() { KI exec deploy/legacy-core -c legacy-core -- touch "$@"; }
run() { # base files-json fmt mode passes clients [ns]  -> JSON line
  local spec; spec=$(jq -cn --arg b "$1" --argjson f "$2" --arg fmt "$3" --arg m "$4" --argjson p "$5" --argjson c "$6" --argjson ns "${7:-$NS}" '{base:$b,files:$f,fmt:$fmt,mode:$m,passes:$p,clients:$c,ns:$ns}')
  tools_py "$spec"
}
fj() { jq -cn '[$ARGS.positional[]|{path:.,stream:0}]' --args "$@"; }
cnt() { for b in "$PA" "$PB"; do curl -s "$b/internal/status" | jq -c '.affinity|{hit:.frame_local_hit,miss:.frame_local_miss,fwd:.forwarded,fb:.affinity_fallback,peers:(.peers|length)}'; done | jq -s -c '{hit:(map(.hit)|add),miss:(map(.miss)|add),fwd:(map(.fwd)|add),fb:(map(.fb)|add),peers:.[0].peers}'; }
show() { echo "    $1: $(echo "$2" | jq -c '{requests,errors,hit_rate,p50,p95,p99,hit_p95,miss_p50,miss_p95,pods,wall_s,bytes_avg}')"; }
hit_gate() { local label="$1" r="$2" min="$3"; local hr; hr=$(echo "$r" | jq -r .hit_rate); [[ "$(echo "$r" | jq -r .errors)" == 0 ]] || { bad "$label: errors $(echo "$r" | jq -c .error_samples)"; return; }
  awk -v h="$hr" -v m="$min" 'BEGIN{exit !(h>=m)}' && ok "$label: hit rate $(awk -v h=$hr 'BEGIN{printf "%.1f", h*100}')%" || bad "$label: hit rate $(awk -v h=$hr 'BEGIN{printf "%.1f", h*100}')% < $(awk -v m=$min 'BEGIN{print m*100}')%"; }
# ---- (0) topology ----
for b in "$PA" "$PB"; do curl -s "$b/internal/status" | jq -c '{pod,peers:.affinity.peers,enabled:.affinity.enabled}'; done
[[ "$(curl -s "$PA/internal/status" | jq -r '.affinity.peers|length')" == 2 ]] && ok "each replica sees 2 peers" || bad "peer set incomplete"
# ---- (1) hit rate, affinity on ----
fresh "$S1" "$S2" "$S3" "$S4"
echo "  legacy reference (fresh file, sequential, new connection per request)"
r=$(run "$LIN" "$(fj $S1)" png seq 1 1); show "L png 0..239" "$r"; LH_PNG=$(echo "$r" | jq -r .hit_rate); LCOLD_PNG="$r"
r=$(run "$LIN" "$(fj $S1)" jpg seq 1 1); show "L jpg 0..239" "$r"; LH_JPG=$(echo "$r" | jq -r .hit_rate)
echo "  media-inspector, affinity on, 2 replicas (via the Service)"
c0=$(cnt)
r=$(run "$PIN" "$(fj $S2)" png seq 1 1); show "P png 0..239" "$r"; hit_gate "P png sequential" "$r" 0.90; PCOLD_PNG="$r"
echo "$r" | jq -e '.pods|length==1' >/dev/null && ok "single file: one owner pod answered every request (X-SI-Pod: $(echo "$r" | jq -c .pods))" || bad "single file served by several pods: $(echo "$r" | jq -c .pods)"
r=$(run "$PIN" "$(fj $S2)" jpg seq 1 1); show "P jpg 0..239" "$r"; hit_gate "P jpg sequential" "$r" 0.90
fresh "$S1" "$S2" "$S3" "$S4"
r=$(run "$PIN" "$(fj $S1 $S2 $S3 $S4)" png seq 1 1); show "P png, 4 files in parallel" "$r"; hit_gate "P png 4 files parallel" "$r" 0.90
echo "$r" | jq -e '.pods|length==2' >/dev/null && ok "4 files: both pods serve (X-SI-Pod: $(echo "$r" | jq -c .pods))" || bad "4 files: pods $(echo "$r" | jq -c .pods)"
fresh "$S1" "$S2" "$S3" "$S4"
r=$(run "$PIN" "$(fj $S1 $S2 $S3 $S4)" jpg seq 1 1); show "P jpg, 4 files in parallel" "$r"; hit_gate "P jpg 4 files parallel" "$r" 0.90
c1=$(cnt); echo "    counters before $c0 after $c1"
f0=$(echo "$c0" | jq .fwd); f1=$(echo "$c1" | jq .fwd); (( f1 > f0 )) && ok "forwarded > 0 ($((f1-f0)) hops), affinity_fallback $(echo "$c1" | jq .fb)" || bad "no forwarded requests"
echo "    reference: legacy hit rate png $LH_PNG jpg $LH_JPG (expected 11/12 = 0.917 and 23/24 = 0.958)"
# ---- (3) warm p95 ----
# p95 of 720 warm requests is noisy at 3-10 ms (one run 1.42x, the next 1.63x for the same code), so each configuration is measured REPS times,
# alternating L and P, and the gate is the ratio of the MEDIAN p95s (all values are printed). Four configurations: 640x360 and 1080p files,
# 1 and 4 clients, PNG. "P direct" talks to the owner pod IP (no hop): the best case any gateway stickiness could give.
REPS="${REPS:-5}"
med() { python3 -c "import sys,statistics;print(round(statistics.median(float(x) for x in sys.argv[1:]),2))" "$@"; }
podip() { KI get pod "$1" -o jsonpath='{.status.podIP}'; }
warm_compare() { # label file clients fmt
  local label="$1" f="$2" cl="$3" fmt="${4:-png}" i rl rp rd l_ps="" p_ps="" d_ps="" owner oip
  fresh "$f"; run "$LIN" "$(fj $f)" "$fmt" seq 1 1 >/dev/null; r=$(run "$PIN" "$(fj $f)" "$fmt" seq 1 1)
  owner=$(echo "$r" | jq -r '.pods|keys[0]'); oip=$(podip "$owner"); run "http://$oip:8080" "$(fj $f)" "$fmt" seq 1 1 >/dev/null
  for ((i=0; i<REPS; i++)); do
    rl=$(run "$LIN" "$(fj $f)" "$fmt" shuffle 3 "$cl"); rp=$(run "$PIN" "$(fj $f)" "$fmt" shuffle 3 "$cl"); rd=$(run "http://$oip:8080" "$(fj $f)" "$fmt" shuffle 3 "$cl")
    l_ps="$l_ps $(echo "$rl" | jq .p95)"; p_ps="$p_ps $(echo "$rp" | jq .p95)"; d_ps="$d_ps $(echo "$rd" | jq .p95)"
  done
  local lm pm dm; lm=$(med $l_ps); pm=$(med $p_ps); dm=$(med $d_ps)
  echo "    $label, $cl client(s): p95 ms  L [$l_ps ] median $lm | P via Service [$p_ps ] median $pm | P direct to owner [$d_ps ] median $dm"
  WARM_RATIO=$(awk -v l=$lm -v p=$pm 'BEGIN{printf "%.2f", p/l}'); WARM_DIRECT=$(awk -v l=$lm -v p=$dm 'BEGIN{printf "%.2f", p/l}')
  awk -v l="$lm" -v p="$pm" 'BEGIN{exit !(p<=1.5*l)}' && ok "warm p95 $label, $cl client(s): P $pm ms <= 1.5 x L $lm ms (median of $REPS; ratio $WARM_RATIO; no-hop ratio $WARM_DIRECT)" || bad "warm p95 $label, $cl client(s): P $pm ms > 1.5 x L $lm ms (median of $REPS; ratio $WARM_RATIO; no-hop ratio $WARM_DIRECT)"
}
echo "  warm p95 (in-cluster, Service to Service; $REPS alternating repetitions per configuration)"
set -- $STEP_FILES
warm_compare "640x360 png" "$S2" 1; warm_compare "640x360 png" "$S3" 4
warm_compare "1080p png" "$PROG" 1; warm_compare "1080p png" "$PROG" 4
warm_compare "640x360 jpg (body-size check)" "$S4" 1 jpg
# gateway figure (record)
fresh "$S2"; run "$PIN" "$(fj $S2)" png seq 1 1 >/dev/null
rg=$(tools_py "$(jq -cn --arg b "$GIN" --argjson f "$(fj $S2)" --argjson ns "$NS" '{base:$b,files:$f,fmt:"png",mode:"shuffle",passes:3,clients:1,ns:$ns}')" 2>&1 | tail -1); show "P warm png via gateway (traefik svc), 1 client" "$rg"
rg4=$(tools_py "$(jq -cn --arg b "$GIN" --argjson f "$(fj $S2)" --argjson ns "$NS" '{base:$b,files:$f,fmt:"png",mode:"shuffle",passes:3,clients:4,ns:$ns}')" 2>&1 | tail -1); show "P warm png via gateway, 4 clients" "$rg4"
# the design's fallback (a sticky gateway) is Traefik-specific: only record what the cluster offers (read-only)
echo "  fallback evaluation (read-only): Gateway API sessionPersistence in the installed HTTPRoute CRD: $(K get crd httproutes.gateway.networking.k8s.io -o json 2>/dev/null | jq -c '[.. | objects | select(has("sessionPersistence"))] | length') ; TraefikService CRD: $(K get crd traefikservices.traefik.io -o name 2>/dev/null || echo absent)"
# ---- (4) cold step latency ----
echo "  cold stepping latency (sequential from a fresh file; misses = first frame of each decode window): L miss p50/p95 $(echo "$LCOLD_PNG" | jq -c '[.miss_p50,.miss_p95]') ms, P $(echo "$PCOLD_PNG" | jq -c '[.miss_p50,.miss_p95]') ms; all-request p50/p95 L $(echo "$LCOLD_PNG" | jq -c '[.p50,.p95]') P $(echo "$PCOLD_PNG" | jq -c '[.p50,.p95]')"
# ---- (5) emptyDir usage after stepping through the two 1080p files completely (PNG ~3 MB each: > 2 GiB written) ----
echo "  emptyDir usage: every frame of the 1080p prog file, 12 times with a fresh mtime each time (12 x ~0.22 GB > the 2 GiB prune limit)"
for i in $(seq 12); do fresh "$PROG"; rr=$(run "$PIN" "$(fj $PROG)" png seq 1 1 "$(python3 -c 'print(list(range(500)))')"); [[ $i == 1 || $i == 12 ]] && show "P prog n=0..499 png, round $i" "$rr"
  [[ "$(echo "$rr" | jq .errors)" == 0 ]] || bad "stepping round $i: errors $(echo "$rr" | jq -c .error_samples)"; done
for p in $(api_pods); do u=$(KI exec "pod/$p" -- sh -c "du -sk $MCACHE/frames | cut -f1; ls $MCACHE/frames | wc -l" | tr '\n' ' '); echo "    $p frames: $u (KiB, folders)"; kb=${u%% *}; (( kb < 2200000 )) && ok "$p: emptyDir frame cache $((kb/1024)) MiB <= 2.1 GiB after ~2.6 GB of frames were written (legacy prune, sizeLimit 3Gi not hit)" || bad "$p: frame cache $((kb/1024)) MiB > 2.1 GiB"; done
echo "    node root disk: $(node 'df -h / | tail -1' 2>/dev/null)"
# ---- (2) affinity off (record only) ----
echo "  affinity.enabled=false (record only; expected well below 90%)"
AFF_RESTORE=1
HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-inspector" --reset-then-reuse-values --set affinity.enabled=false --wait --timeout 300s >/dev/null && ok "helm upgrade affinity.enabled=false" || bad "helm upgrade failed"
KI rollout status deploy/media-inspector-api --timeout=180s >/dev/null; pods_pf_start
fresh "$S1" "$S2" "$S3" "$S4"
r=$(run "$PIN" "$(fj $S1)" png seq 1 1); show "P(aff off) png 0..239" "$r"; echo "$r" | jq -e '.pods|length==2' >/dev/null && ok "affinity off: both pods answer one file stream (X-SI-Pod: $(echo "$r" | jq -c .pods))" || echo "    NOTE pods $(echo "$r" | jq -c .pods)"
OFF_PNG=$(echo "$r" | jq -r .hit_rate)
r=$(run "$PIN" "$(fj $S1)" jpg seq 1 1); show "P(aff off) jpg 0..239" "$r"; OFF_JPG=$(echo "$r" | jq -r .hit_rate)
r=$(run "$PIN" "$(fj $S1 $S2 $S3 $S4)" png seq 1 1); show "P(aff off) png 4 files parallel" "$r"; OFF_P4=$(echo "$r" | jq -r .hit_rate)
echo "    RECORD affinity off: hit rate png $OFF_PNG, jpg $OFF_JPG, 4 files $OFF_P4 (on: see above)"
awk -v h="$OFF_PNG" 'BEGIN{exit !(h<0.9)}' && ok "affinity off drops the hit rate below 90% (png $OFF_PNG): affinity is what keeps it up" || echo "    NOTE: hit rate stays >= 90% without affinity (png $OFF_PNG)"
HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-inspector" --reset-then-reuse-values --set affinity.enabled=true --wait --timeout 300s >/dev/null && { AFF_RESTORE=0; ok "affinity restored (enabled=true)"; } || bad "could not restore affinity"
KI rollout status deploy/media-inspector-api --timeout=180s >/dev/null
finish
