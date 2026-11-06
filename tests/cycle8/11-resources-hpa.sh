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
pgconn() { K -n "$DATA_NS" exec si-pg-1 -c postgres -- psql -U postgres -Atc "select usename||'='||count(*) from pg_stat_activity where backend_type='client backend' group by usename order by usename" 2>/dev/null | tr '\n' ' '; }
# CNPG connection sampler (read-only pg_stat_activity, per role) every 30 s during the load: max for role scte35 and in total (max_connections 100)
( for _i in $(seq 1 24); do echo "$(date +%s) $(pgconn)"; sleep 30; done > "${TMPDIR:-/tmp}/si8-pgconn.$$" ) &
SAMP=$!
TSECS="${TSECS:-600}"
echo "  --- $TABS tabs for $TSECS s  (start $(date -u +%FT%TZ))"
run_tabs "$TABS" "$TSECS"
echo "  (load end $(date -u +%FT%TZ))"
if [[ $MAXR -lt 3 && "${ESC:-1}" == 1 ]]; then
  echo "  HPA stayed at $MAXR after $TABS tabs (CPU target 70% of 200m); one escalation: $BIG tabs for 480 s"
  run_tabs "$BIG" 480
fi
[[ $MAXR -ge 3 ]] && ok "HPA scaled up to $MAXR replicas under load" || bad "HPA never scaled above $MAXR under the load (tabs $TABS, escalation ${ESC:-1}) (CPU too low to reach 70%: see top lines)"
kill $SAMP 2>/dev/null; wait $SAMP 2>/dev/null
echo "  pg connections per role during the run (epoch role=count ...):"; sed 's/^/    /' "${TMPDIR:-/tmp}/si8-pgconn.$$"
mx=$(grep -o 'scte35=[0-9]*' "${TMPDIR:-/tmp}/si8-pgconn.$$" | cut -d= -f2 | sort -n | tail -1); tot=$(awk '{t=0; for(i=2;i<=NF;i++){split($i,a,"="); t+=a[2]} if(t>m)m=t} END{print m+0}' "${TMPDIR:-/tmp}/si8-pgconn.$$")
echo "  max scte35 connections $mx, max total client backends $tot"
[[ -n "$mx" && "$mx" -le 28 ]] && ok "role scte35 connections stay bounded (max $mx <= 28 = 6 API x 4 pool + ingest/misc)" || bad "scte35 connection count $mx"
[[ "$tot" -le 60 ]] && ok "total client backends stay sane (max $tot of max_connections 100)" || bad "total client backends $tot"
rm -f "${TMPDIR:-/tmp}/si8-pgconn.$$"
echo "  --- scale down (wait <= 12 min)"
t0=$(date +%s); down=0
for ((i=0; i<72; i++)); do line=$(hpa); [[ ${line%%/*} == 2 && "$(KS get deploy scte35-service-api -o jsonpath='{.status.readyReplicas}')" == 2 ]] && { down=1; break; }; sleep 10; done
[[ $down == 1 ]] && ok "HPA back to 2 replicas $(( $(date +%s) - t0 )) s after the load ended" || bad "HPA did not scale back to 2 in 12 min ($(hpa))"
echo "  after: $(hpa)"; KS get pods -l app.kubernetes.io/name=scte35-service --no-headers | awk '{print "    "$1, $2, "restarts="$4}'
KS get pods -l app.kubernetes.io/name=scte35-service -o json | jq -e '[.items[].status.containerStatuses[].restartCount]|add==0' >/dev/null && ok "no restarts / OOM during the load" || bad "restarts during the load"
finish
