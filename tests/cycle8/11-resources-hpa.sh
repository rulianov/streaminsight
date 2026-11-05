#!/usr/bin/env bash
# 10.7 performance and HPA on the REAL service, staging only, bounded: (1) P vs L timing for Q2 / facets, (2) 20 simulated SCTE-35 tabs (list limit=2000 every 5 s, facets every 30 s) for 10 min; if the HPA has not
# scaled up by then, ONE escalation to 60 tabs for 8 min (hard cap 18 min of load in total), (3) scale-down back to 2 (HPA default stabilisation 5 min, wait <= 12 min). The load runs inside the cluster (si8-drv).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
TABS="${TABS:-20}"; BIG="${BIG_TABS:-60}"
wait_lag 60 || bad "not caught up"
hpa() { KS get hpa scte35-service-api -o jsonpath='{.status.currentReplicas}/{.status.desiredReplicas} cpu={.status.currentMetrics[0].resource.current.averageUtilization}%'; }
echo "  idle: $(hpa); top:"; KS top pods 2>/dev/null | grep scte35 | sed 's/^/    /'; K -n "$ING_NS" top pods 2>/dev/null | grep -E 'legacy-bridge|legacy-core' | sed 's/^/    /'
[[ "$(KS get hpa scte35-service-api -o jsonpath='{.spec.minReplicas}/{.spec.maxReplicas}/{.spec.metrics[0].resource.target.averageUtilization}')" == 2/6/70 ]] && ok "HPA min 2 / max 6 / CPU 70%" || bad "HPA spec"
[[ "$(KS get pdb scte35-service-api -o jsonpath='{.spec.minAvailable}')" == 1 ]] && ok "PDB minAvailable 1" || bad "PDB spec"
echo "  --- timing P vs L (60 alternating requests each)"
drv_checks d_load.py timing 60
run_tabs() { # n seconds
  bg_start load d_load.py tabs "$1" "$2"
  local t0 end=$(( $(date +%s) + $2 )) maxr=2 line r
  while [[ $(date +%s) -lt $end ]]; do
    sleep 20; line=$(hpa); r=${line%%/*}; [[ $r -gt $maxr ]] && maxr=$r
    echo "    t+$(( $(date +%s) - end + $2 )) s  hpa $line  pods=$(KS get pods -l app.kubernetes.io/name=scte35-service,app.kubernetes.io/component=api --no-headers 2>/dev/null | wc -l | tr -d ' ')  top: $(KS top pods 2>/dev/null | grep scte35-service-api | awk '{printf "%s/%s ", $2, $3}')"
  done
  bg_wait load 60; bg_tally load; MAXR=$maxr
}
echo "  --- $TABS tabs for 600 s"
run_tabs "$TABS" 600
if [[ $MAXR -lt 3 ]]; then
  echo "  HPA stayed at $MAXR after $TABS tabs (CPU target 70% of 200m); one escalation: $BIG tabs for 480 s"
  run_tabs "$BIG" 480
fi
[[ $MAXR -ge 3 ]] && ok "HPA scaled up to $MAXR replicas under load" || bad "HPA never scaled above $MAXR under $BIG tabs (CPU too low to reach 70%: see top lines)"
echo "  --- scale down (wait <= 12 min)"
t0=$(date +%s); down=0
for ((i=0; i<72; i++)); do line=$(hpa); [[ ${line%%/*} == 2 && "$(KS get deploy scte35-service-api -o jsonpath='{.status.readyReplicas}')" == 2 ]] && { down=1; break; }; sleep 10; done
[[ $down == 1 ]] && ok "HPA back to 2 replicas $(( $(date +%s) - t0 )) s after the load ended" || bad "HPA did not scale back to 2 in 12 min ($(hpa))"
echo "  after: $(hpa)"; KS get pods -l app.kubernetes.io/name=scte35-service --no-headers | awk '{print "    "$1, $2, "restarts="$4}'
KS get pods -l app.kubernetes.io/name=scte35-service -o json | jq -e '[.items[].status.containerStatuses[].restartCount]|add==0' >/dev/null && ok "no restarts / OOM during the load" || bad "restarts during the load"
finish
