#!/usr/bin/env bash
# 6.6 Proxy queue and scaling: KEDA 0 -> 1 -> 0; A/B pair builds in parallel; status polled on BOTH API replicas (never `missing`,
# same status); 6 distinct proxies -> never more than 4 workers, the rest stay running/0.0 in the doc; re-POST of a running /
# complete key creates no new Job; failing source -> failed doc equal to legacy's text, pod Succeeded, re-POST re-queues;
# peak CPU / memory per proxy worker and API pod (kubectl top, every 2 s).
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }
W=$(mktemp -d); SAMP="$W/samples"; trap 'rm -rf "$W"; cleanup' EXIT
sampler() { ( while :; do echo "$(date +%s) live=$(proxy_pods_live | grep -c .) $(K -n "$ING_NS" top pod --no-headers 2>/dev/null | awk '$1 ~ /media-inspector/ {printf "%s:%s:%s ", $1,$2,$3}')" >> "$SAMP"; sleep 2; done ) & SAMPLER_PID=$!; }
wait_no_workers 120 && ok "idle: 0 live proxy worker pods" || bad "worker pods still live: $(proxy_pods_live | tr '\n' ' ')"
sampler
# ---- (1) KEDA 0 -> 1 -> 0 with one small proxy ----
body=$(jq -cn --arg p "$SHORT" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}')
t0=$(now_s); r=$(proxy_post P "$body"); k=$(echo "$r" | jq -r .key)
[[ "$(echo "$r" | jq -r .status)" == running ]] && echo "$r" | jq -e '.progress==0' >/dev/null && ok "POST -> $(echo "$r" | jq -c .) (202 doc: running 0.0)" || bad "POST answer $r"
[[ "$(db_sql "SELECT status FROM proxy_jobs WHERE key=%s" "$k")" =~ ^(queued|running)$ ]] && ok "row in proxy_jobs ($(status_row "$k"))" || bad "no row"
seen=0; for ((i=0; i<60; i++)); do [[ -n "$(proxy_pods_live)" ]] && { seen=$i; break; }; sleep 0.5; done
(( i < 60 )) && ok "KEDA started a worker pod $(awk -v a=$t0 -v b=$(now_s) 'BEGIN{printf "%.1f",b-a}') s after the POST (0 -> 1)" || bad "no worker pod within 30 s"
d=$(wait_proxy P "$k" 120); [[ "$(echo "$d" | jq -r .status)" == complete ]] && ok "short proxy complete in $(awk -v a=$t0 -v b=$(now_s) 'BEGIN{printf "%.0f",b-a}') s total" || bad "short proxy: $d"
t1=$(now_s); wait_no_workers 90 && ok "back to 0 live worker pods $(awk -v a=$t1 -v b=$(now_s) 'BEGIN{printf "%.0f",b-a}') s after completion (1 -> 0)" || bad "worker pods still live after completion"
jobs_before=$(KI get jobs -l app.kubernetes.io/component=proxy -o name | sort)
# re-POST of a complete key: complete doc, no new Job
r2=$(proxy_post P "$body"); sleep 8
new_jobs=$(comm -13 <(echo "$jobs_before") <(KI get jobs -l app.kubernetes.io/component=proxy -o name | sort))
[[ "$(echo "$r2" | jq -r .status)" == complete && -z "$new_jobs" && -z "$(proxy_pods_live)" ]] && ok "re-POST of a complete key returns the complete doc and creates no Job" || bad "re-POST complete: $(echo "$r2" | jq -c '{status}') new jobs: [$new_jobs] live pods: [$(proxy_pods_live)]"
# ---- (2) A/B pair in parallel, status from both replicas ----
KI exec deploy/legacy-core -c legacy-core -- touch "$LONGA" "$LONGB"
ba=$(jq -cn --arg p "$LONGA" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}'); bb=$(jq -cn --arg p "$LONGB" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}')
t0=$(now_s); ra=$(proxy_post P "$ba"); rb=$(proxy_post P "$bb"); ka=$(echo "$ra" | jq -r .key); kb=$(echo "$rb" | jq -r .key)
[[ "$ka" != "$kb" ]] && ok "A and B have distinct keys" || bad "A/B keys equal"
peak=0; both=0; miss=0; mism=0; reads=0; maxdiff=0
for ((i=0; i<180; i++)); do
  live=$(proxy_pods_live | grep -c .); (( live > peak )) && peak=$live
  da=$(proxy_doc A "$ka"); db=$(proxy_doc B "$ka"); ea=$(proxy_doc A "$kb"); eb=$(proxy_doc B "$kb"); reads=$((reads+4))
  for d in "$da" "$db" "$ea" "$eb"; do [[ "$(echo "$d" | jq -r .status)" == missing ]] && miss=$((miss+1)); done
  # A is read before B (~0.1 s apart): "A running, B complete" is just the moment the build finished between the two reads. What must never
  # happen is B behind A in time or any `missing`/`failed` on one replica only.
  sa=$(echo "$da" | jq -r .status); sb=$(echo "$db" | jq -r .status)
  [[ "$sa" == "$sb" || ( "$sa" == running && "$sb" == complete ) ]] || mism=$((mism+1))
  diff=$(awk -v a="$(echo "$da" | jq -r '.progress // 0')" -v b="$(echo "$db" | jq -r '.progress // 0')" 'BEGIN{d=a-b; if(d<0)d=-d; print d}'); maxdiff=$(awk -v a="$maxdiff" -v b="$diff" 'BEGIN{print (b>a)?b:a}')
  pa=$(echo "$da" | jq -r '.progress // 0'); pb=$(echo "$ea" | jq -r '.progress // 0'); awk -v a="$pa" -v b="$pb" 'BEGIN{exit !(a>0 && b>0 && a<1 && b<1)}' && both=$((both+1))
  [[ "$(echo "$da" | jq -r .status)" == complete && "$(echo "$ea" | jq -r .status)" == complete ]] && break; sleep 1
done
echo "  A/B: $((i+1)) polls x4 ($reads reads): live worker pods peak $peak, polls with both progressing $both, missing seen $miss, replica status mismatches $mism, max progress difference between replicas $maxdiff"
(( peak >= 2 )) && ok "A and B built in parallel (peak $peak live worker pods)" || bad "A/B were not parallel (peak $peak)"
(( both >= 1 )) && ok "both progressed concurrently in $both polls" || bad "no poll saw both with 0<progress<1"
(( miss == 0 )) && ok "status polled on BOTH replicas: never missing ($reads reads)" || bad "$miss `missing` answers from a replica"
(( mism == 0 )) && ok "same status on both replicas in every poll (only the finishing instant may differ by the 0.1 s between the two reads; progress differs at most $maxdiff)" || bad "$mism status mismatches between replicas"
[[ "$(proxy_doc A "$ka" | jq -cS 'del(.created)')" == "$(proxy_doc B "$ka" | jq -cS 'del(.created)')" && "$(proxy_doc A "$kb" | jq -r .status)" == complete ]] && ok "complete docs identical on both replicas" || bad "complete docs differ between replicas"
t1=$(now_s); wait_no_workers 60 && ok "0 live worker pods within 60 s after completion ($(awk -v a=$t1 -v b=$(now_s) 'BEGIN{printf "%.0f",b-a}') s)" || bad "workers still live 60 s after completion"
# ---- (3) six distinct proxies: max 4 concurrent ----
echo "  six distinct proxies (2 files x widths 960/1280 x deint off/bwdif)"
keys=(); n=0; for f in "$LONGA" "$LONGB"; do for w in 960 1280; do for dn in off bwdif; do
  [[ $n -ge 6 ]] && break; [[ "$w$dn" == "1280off" ]] && continue
  r=$(proxy_post P "$(jq -cn --arg p "$f" --argjson w "$w" --arg d "$dn" '{path:$p,stream:0,width:$w,deint:$d,parity:"auto"}')"); keys+=("$(echo "$r" | jq -r .key)"); n=$((n+1))
done; done; done
echo "  queued: ${#keys[@]} keys"
peak=0; waiting_seen=0; allrun=1
for ((i=0; i<400; i++)); do
  live=$(proxy_pods_live | grep -c .); (( live > peak )) && peak=$live
  done_n=0; wait0=0
  for k in "${keys[@]}"; do d=$(proxy_doc P "$k"); s=$(echo "$d" | jq -r .status); [[ "$s" == complete ]] && done_n=$((done_n+1)); [[ "$s" == running ]] && echo "$d" | jq -e '.progress==0' >/dev/null && wait0=$((wait0+1)); [[ "$s" == missing || "$s" == failed ]] && allrun=0; done
  (( live >= 4 && wait0 >= 1 )) && waiting_seen=1
  (( done_n == ${#keys[@]} )) && break; sleep 1.5
done
echo "  peak live worker pods: $peak; all complete after $((i+1)) polls"
(( peak <= 4 )) && ok "never more than 4 workers at once (peak $peak)" || bad "more than 4 workers: $peak"
(( peak == 4 )) && ok "reached the cap of 4 concurrent workers" || echo "  NOTE: peak $peak < 4 (builds too short to overlap more)"
(( waiting_seen )) && ok "with 4 workers busy the rest stayed running/0.0 in the doc (queued rows)" || echo "  NOTE: did not observe 4 busy + a waiting 0.0 doc at the same poll"
(( done_n == ${#keys[@]} && allrun )) && ok "all ${#keys[@]} proxies completed, none missing/failed" || bad "only $done_n of ${#keys[@]} complete (allrun=$allrun)"
# re-POST of a running key (new key, then immediately again): same running doc, row stays single
KI exec deploy/legacy-core -c legacy-core -- touch "$LONGB"
bx=$(jq -cn --arg p "$LONGB" '{path:$p,stream:0,width:960,deint:"yadif",parity:"auto"}'); r1=$(proxy_post P "$bx"); r2=$(proxy_post P "$bx"); kx=$(echo "$r1" | jq -r .key)
[[ "$(echo "$r2" | jq -r .key)" == "$kx" && "$(echo "$r2" | jq -r .status)" == running ]] && ok "re-POST of a queued/running key returns its running doc" || bad "re-POST running: $r2"
[[ "$(db_sql "SELECT count(*) FROM proxy_jobs WHERE key=%s" "$kx")" == 1 ]] && ok "single row for the key" || bad "duplicate rows"
sleep 12; r3=$(proxy_post P "$bx"); echo "  (running re-POST later: $(echo "$r3" | jq -c .))"
wait_proxy P "$kx" 200 >/dev/null; wait_no_workers 90 >/dev/null
# ---- (4) failing source: failed doc, text equal to legacy, pod Succeeded, re-POST re-queues ----
bad_body=$(jq -cn --arg p "$BADSRC" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}')
rl=$(proxy_post L "$bad_body"); kl=$(echo "$rl" | jq -r .key); dl=$(wait_proxy L "$kl" 60)
rp=$(proxy_post P "$bad_body"); kp=$(echo "$rp" | jq -r .key); dp=$(wait_proxy P "$kp" 120)
[[ "$kl" == "$kp" ]] && ok "failing source: keys equal" || bad "failing source: keys differ"
echo "  legacy: $(echo "$dl" | jq -c .)"; echo "  service: $(echo "$dp" | jq -c .)"
[[ "$(echo "$dp" | jq -r .status)" == failed && "$(echo "$dp" | jq -r .error)" == "$(echo "$dl" | jq -r .error)" ]] && ok "failed doc: status failed and error text equal to legacy's ($(echo "$dp" | jq -r .error | head -c 100))" || bad "failed doc differs"
[[ "$(proxy_doc A "$kp" | jq -r .status)" == failed && "$(proxy_doc B "$kp" | jq -r .status)" == failed ]] && ok "failed doc visible on both replicas" || bad "failed doc not on both replicas"
sleep 3; ph=$(KI get pods -l app.kubernetes.io/component=proxy -o jsonpath='{range .items[*]}{.status.phase}{"\n"}{end}' | sort | uniq -c | tr '\n' ' '); echo "  proxy pod phases: $ph"
fp=$(KI get pods -l app.kubernetes.io/component=proxy --field-selector=status.phase=Failed -o name | wc -l | tr -d ' '); [[ "$fp" == 0 ]] && ok "no worker pod ended Failed (a failed build is a successful pod)" || bad "$fp worker pods Failed"
tl=$(KI exec deploy/media-inspector-api -- sh -c "ls $MCACHE/proxy | grep 'tmp.mp4$' || true" 2>/dev/null); [[ -z "$tl" ]] && ok "no .tmp.mp4 left on the share" || bad "leftover .tmp.mp4: $tl"
r=$(proxy_post P "$bad_body"); [[ "$(echo "$r" | jq -r .status)" == running ]] && ok "re-POST of a failed key re-queues it (running 0.0)" || bad "re-POST failed: $r"
d=$(wait_proxy P "$kp" 120); [[ "$(echo "$d" | jq -r .status)" == failed && "$(attempts_of "$kp")" == 0 ]] && ok "re-queued failure fails again, attempts=0 (a failed build is not a crash)" || bad "second failure: $d attempts=$(attempts_of "$kp")"
# ---- resources ----
kill "$SAMPLER_PID" 2>/dev/null; SAMPLER_PID=""
echo "  peak usage from $(wc -l < "$SAMP") samples (every 2 s):"
python3 - "$SAMP" <<'PY'
import re, sys, collections
peak = collections.defaultdict(lambda: [0, 0])
for line in open(sys.argv[1]):
    for tok in line.split()[2:]:
        name, cpu, mem = (tok.split(":") + ["", ""])[:3]
        c = int(cpu.rstrip("m") or 0); m = int(re.sub(r"\D", "", mem) or 0)
        kind = "proxy-worker" if "proxy" in name else "api"
        peak[kind][0] = max(peak[kind][0], c); peak[kind][1] = max(peak[kind][1], m)
for k, (c, m) in sorted(peak.items()):
    print("    %-13s peak cpu %5d m (%.1f cores)  peak mem %d Mi" % (k, c, c / 1000, m))
PY
finish
