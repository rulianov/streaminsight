#!/usr/bin/env bash
# G14: rate limits and write budget. (1) 200 scratch CRs -> pod creates at most 10/s (burst 20): read from the pods' creationTimestamps (1 s resolution) and si_pod_actions_total.
# (2) A model-constant change re-sizes every pod IN PLACE at <= 5/s with 0 restarts (helm upgrade --set config.model.version=c13-g14 --set config.model.cpuBaseMilli=76 ...; restore afterwards).
# (3) 1 h steady state with 13 + 200 CRs: CR status writes only on change (target < 1 per CR per hour), pod writes ~0.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g14 1
for i in $(seq 1 ${N:-200}); do mkcr "c13-g14-$i" "c13-g14-$i" "$(gen_url g14)" expected=2000000 seconds=5; done
wait_for 600 "200 scratch pods Running" bash -c "[[ \$(kubectl -n $ING_NS get pods -l app.kubernetes.io/managed-by=source-controller --field-selector status.phase=Running --no-headers | wc -l) -ge $((13+${N:-200})) ]]" && ok "200 scratch pods Running" || bad "not all Running"
KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq -r '.items[]|select(.metadata.name|startswith("probe-c13-g14"))|.metadata.creationTimestamp' | sort | uniq -c | sort -rn | head -3 | sed 's/^/  creates per second: /'
peak=$(KI get pods -o json | jq -r '.items[]|select(.metadata.name|startswith("probe-c13-g14"))|.metadata.creationTimestamp' | sort | uniq -c | sort -rn | head -1 | awk '{print $1}')
check "no second saw more than burst 20 creates" test "${peak:-0}" -le 20
check "2 s windows carry at most ~30 creates (10/s after the burst)" bash -c "kubectl -n $ING_NS get pods -o json | jq -r '.items[]|select(.metadata.name|startswith(\"probe-c13-g14\"))|.metadata.creationTimestamp|fromdateiso8601' | sort -n | awk '{t[NR]=\$1} END{m=0; for(i=1;i<=NR;i++){c=0; for(j=i;j<=NR && t[j]<t[i]+2;j++)c++; if(c>m)m=c}; exit m>31}'"
if [[ -z "${SKIP_REFIT:-}" ]]; then
echo "== refit: model change re-sizes in place, paced"
r0=$(KI get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add'); n0=$(metric 'si_pod_resize_total')
echo "  >> now: helm upgrade source-controller ... --set config.model.version=c13-g14 --set config.model.cpuBaseMilli=76  (press return when done)"; read -r _
t0=$(date +%s); wait_for 600 "all pods on the new model" bash -c "[[ \$(kubectl -n $ING_NS get livesource -o json | jq '[.items[]|select(.status.sizing.modelVersion!=\"c13-g14\")]|length') -eq 0 ]]"; t1=$(date +%s)
n1=$(metric 'si_pod_resize_total'); echo "  $(awk -v a=$n0 -v b=$n1 'BEGIN{print b-a}') resize calls in $((t1-t0)) s"
check "paced at <= 5 resize calls per second on average (incl. the limit step)" awk -v a="$n0" -v b="$n1" -v dt="$((t1-t0+1))" 'BEGIN{exit !((b-a)/dt <= 5.5)}'
check "0 container restarts, same pod set" bash -c "[[ \$(kubectl -n $ING_NS get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add') == $r0 ]]"
fi
echo "== steady state ${STEADY_S:-3600} s"
f0=$(metrics_raw | grep "^si_status_patch_fields_total" | sort); w0=$(metric 'si_api_writes_total\{resource="livesources/status"'); p0=$(metric 'si_api_writes_total\{resource="pods"'); sleep "${STEADY_S:-3600}"
w1=$(metric 'si_api_writes_total\{resource="livesources/status"'); p1=$(metric 'si_api_writes_total\{resource="pods"'); crs=$(KI get livesource --no-headers | wc -l | tr -d ' ')
echo "  CR status writes $w0 -> $w1 over ${STEADY_S:-3600} s for $crs CRs; pod writes $p0 -> $p1"
f1=$(metrics_raw | grep "^si_status_patch_fields_total" | sort); echo "  si_status_patch_fields_total before:"; echo "$f0" | sed 's/^/    /'; echo "  after:"; echo "$f1" | sed 's/^/    /'
check "no event.failed (F-9) in the operator log" test "$(op_logs 2h | grep -c 'event.failed')" -eq 0
check "CR status writes < 1 per CR per hour" awk -v a="$w0" -v b="$w1" -v n="$crs" -v s="${STEADY_S:-3600}" 'BEGIN{exit !((b-a)/n < s/3600)}'
finish
