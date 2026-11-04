#!/usr/bin/env bash
# 8.11 / 8.12 gateway, route enable / disable and rollbacks on the REAL release (staging). The route is enabled only for these checks and is OFF again at the end (trap).
#  R1 enable the route (short toggle): X-Served-By on /api/alarms* and /v1/alarms, other owners unchanged, UI call sequence, live latency through G
#  R2 route-disable under a 5 rps loop through G: responses lose X-Served-By within 10 s, legacy serves, bridge/ingest keep running; re-enable; 0 non-2xx
#  R3 rolling update (pod annotation) under the loop: 0 non-2xx          R4 helm rollback alarm-service under the loop: 0 non-2xx
#  R5 helm rollback legacy-bridge (Recreate): publish gap, no loss / duplicates afterwards         R6 schema version 1 only
# Loops run in the cluster (si7-drv) against the node address of the gateway.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
fault_begin route-rollbacks
LAT_G_S="${LAT_G_S:-600}"; LOOP_S="${LOOP_S:-100}"
restore() { al_set --set route.enabled=false >/dev/null 2>&1; }
trap restore EXIT INT TERM
wait_lag 90 || bad "not caught up at start"
g0=$(drv d_tool.py http "http://192.0.2.105/api/alarms/facets" >/dev/null && echo up); [[ "$g0" == up ]] && ok "gateway reachable from the cluster (192.0.2.105)" || { bad "gateway not reachable"; finish; exit 1; }
hdr() { K -n "$STG_NS" exec si7-drv -- python -c "
import sys; sys.path.insert(0,'/work')
from lib7 import G, http_req
s,h,b,t = http_req(G, sys.argv[1]); print(s, h.get('x-served-by','-'))" "$1"; }
# ---- R1
[[ "$(hdr /api/alarms/facets)" == "200 -" || "$(hdr /api/alarms/facets)" == "200 legacy-core" ]] && ok "before: /api/alarms/facets is served by legacy-core ($(hdr /api/alarms/facets))" || bad "before: $(hdr /api/alarms/facets)"
rev0=$(rev_of "$STG_NS" "$AL_REL"); echo "  alarm-service helm revision before: $rev0"
t0=$(now); al_set --set route.enabled=true && ok "helm upgrade --set route.enabled=true" || bad "helm upgrade failed"
sec=$(drv d_tool.py gwheader /api/alarms/list present 60) && ok "route active: X-Served-By: alarm-service on the gateway after ${sec} s (helm returned after $(python3 -c "print(round($(now)-$t0))") s)" || bad "route not active within 60 s"
for p in /api/alarms "/api/alarms/list?minutes=5&limit=5" "/api/alarms/summary?minutes=5" "/api/alarms/timeline?minutes=5" /api/alarms/facets "/v1/alarms?limit=5" /v1/alarms/stats; do
  r=$(hdr "$p"); [[ "$r" == "200 alarm-service" ]] && ok "G $p -> $r" || bad "G $p -> $r"
done
for p in /api/status /api/health /api/analyses "/api/scte35?limit=1" /api/media/captions /api/pq/ /api/alarmsX /v1/files /index.html; do
  r=$(hdr "$p"); [[ "$r" != *alarm-service* ]] && ok "G $p keeps its owner ($r)" || bad "G $p taken by alarm-service ($r)"
done
seq=$(drv d_tool.py gwsequence) && ok "UI Alarms-tab call sequence through G: all 200 JSON ($(echo "$seq" | jq -c '[.[]|.[4]]') ms)" || bad "UI sequence: $seq"
echo "$seq" | jq -e 'all(.[]; .[2]=="alarm-service")' >/dev/null && ok "every call of the sequence served by alarm-service" || bad "a call of the sequence not served by alarm-service"
bg_start latg d_latency.py --seconds "$LAT_G_S" --via-gateway; bg_wait latg $((LAT_G_S + 90)) && bg_tally latg || bad "latency through G did not finish"
# ---- R2 route-disable under load
bg_start loop2 d_load.py --target G --seconds "$LOOP_S" --rps 5 --path-set ui --label route-toggle
sleep 15; t0=$(now); al_set --set route.enabled=false && echo "  route disabled (helm took $(python3 -c "print(round($(now)-$t0,1))") s)"
sec=$(drv d_tool.py gwheader /api/alarms/list absent 10) && ok "after route-disable: responses lack X-Served-By within ${sec} s (legacy serves its full history)" || bad "route-disable not effective within 10 s"
n=$(drv d_tool.py http "http://192.0.2.105/api/alarms/facets" | jq '.codes|length'); echo "  legacy facets codes through G: $n"; [[ "$n" -ge 5 ]] && ok "legacy-core serves the full history again ($n codes, service window has fewer)" || bad "facets codes $n"
wait_lag 20 && ok "bridge and ingest keep the service current while the route is off (lag < 2 s)" || bad "lag after route-disable"
sleep 10; al_set --set route.enabled=true; drv d_tool.py gwheader /api/alarms/list present 30 >/dev/null && ok "re-enabled" || bad "re-enable failed"
bg_wait loop2 $((LOOP_S + 60)); bg_tally loop2
# ---- R3 rolling update
bg_start loop3 d_load.py --target G --seconds "$LOOP_S" --rps 5 --path-set ui --label rolling-update --expect-served-by alarm-service
sleep 10; t0=$(now); al_set --set podAnnotations.si7roll="r$(date +%s)" && ok "helm upgrade with a pod annotation (rolling update of API and ingest) took $(python3 -c "print(round($(now)-$t0))") s" || bad "rolling update failed"
KS rollout status deploy/alarm-service-api --timeout=120s >/dev/null 2>&1; KS rollout status deploy/alarm-service-ingest --timeout=120s >/dev/null 2>&1
bg_wait loop3 $((LOOP_S + 60)); bg_tally loop3
wait_lag 60 && ok "ingest current after the rolling update" || bad "ingest lag after the roll"
revR=$(rev_of "$STG_NS" "$AL_REL")
# ---- R4 helm rollback under load
bg_start loop4 d_load.py --target G --seconds "$LOOP_S" --rps 5 --path-set ui --label helm-rollback   # revision 1 has route.enabled=false: the rollback also turns the route off, so no X-Served-By expectation
sleep 10; t0=$(now); HELM rollback "$AL_REL" "$rev0" -n "$STG_NS" --wait --timeout 180s >/dev/null && ok "helm rollback alarm-service to revision $rev0 took $(python3 -c "print(round($(now)-$t0))") s" || bad "helm rollback failed"
KS rollout status deploy/alarm-service-api --timeout=120s >/dev/null 2>&1
bg_wait loop4 $((LOOP_S + 60)); bg_tally loop4
echo "  after rollback: route object $(KS get httproute alarm-service -o name 2>/dev/null || echo absent); helm revisions: $(HELM -n "$STG_NS" history "$AL_REL" -o json | jq -c 'map(.revision)')"
# ---- R5 bridge rollback (Recreate)
lb0=$(rev_of "$ING_NS" "$LB_REL"); wst=$(bstatus | jq .window_start_ts)
lb_set --set podAnnotations.si7roll="r$(date +%s)" && ok "legacy-bridge helm upgrade (rev $(rev_of "$ING_NS" "$LB_REL"))" || bad "bridge upgrade"
wait_lag 90 >/dev/null; t0=$(now)
HELM rollback "$LB_REL" "$lb0" -n "$ING_NS" --wait --timeout 180s >/dev/null && ok "helm rollback legacy-bridge to revision $lb0" || bad "bridge rollback failed"
d=$(now); wait_lag 60 && ok "after the Recreate rollback the bridge is current $(python3 -c "print(round($(now)-$d,1))") s after helm returned (publish gap < 15 s expected: rollout $(python3 -c "print(round($d-$t0,1))") s)" || bad "bridge not current after rollback"
[[ "$(bstatus | jq .window_start_ts)" == "$wst" ]] && ok "window_start_ts unchanged by the rollback (state in KV)" || bad "window_start_ts changed"
sleep 15; b=$(bstatus); wst=$(echo "$b" | jq .window_start_ts); U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
counts_check "$S" "$U" "after rollbacks"
# ---- R6
sv=$(drv d_tool.py http http://alarm-service-api.streaminsight-staging.svc/v1/alarms/stats >/dev/null; K -n "$STG_NS" exec si7-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['AL_DB_URL']) as c: print(c.execute('select string_agg(v::text, \$\$,\$\$) from schema_version').fetchone()[0])")
[[ "$sv" == 1 ]] && ok "schema_version holds only version 1" || bad "schema_version '$sv'"
restore; trap - EXIT INT TERM
[[ -z "$(KS get httproute alarm-service -o name 2>/dev/null)" ]] && ok "route OFF again at the end (no HTTPRoute alarm-service)" || bad "HTTPRoute still present"
finish
