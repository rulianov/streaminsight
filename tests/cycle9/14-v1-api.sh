#!/usr/bin/env bash
# /v1 API: series (fields, step, errors), stats, purge needs confirmation (the purge itself is only exercised on the scratch API), resync accepted, unknown paths.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
sid=$(sqllr s_export.py streams | jq -r '.[0]'); u=$(now); P=http://metrics-service-api.streaminsight-staging.svc.cluster.local
r=$(drvr d_tool.py http "$P/v1/metrics/sources/$sid/series?since=$(python3 -c "print($u-1800)")&until=$u&step=30&fields=bitrate_bps,loss_ts_packets")
jq -e '.source_id and .step_s==30 and (.fields|length)==2 and (.rows|length)>10 and (.rows[0]|length)==3' <<<"$r" >/dev/null && ok "series: shape, fields, step" || bad "series: $(echo "$r" | cut -c1-200)"
for q in "step=0.5" "fields=nope" "since=0&until=$u&step=1"; do drv d_tool.py http "$P/v1/metrics/sources/$sid/series?$q" >/dev/null 2>&1 && bad "bad query accepted: $q" || ok "400 for $q"; done
drv d_tool.py http "$P/v1/metrics/sources/NOPE/series" >/dev/null 2>&1 && bad "unknown source accepted" || ok "404 for an unknown source"
s=$(pstats); jq -e '.ingest.last_seq>0 and .sources>=1 and .rows_by_table.samples_1s>0 and .raw_floor!=null' <<<"$s" >/dev/null && ok "stats: ingest, sources, rows_by_table, raw_floor" || bad "stats $s"
code=$(KS exec si9-drv -- python -c "
import http.client, json
c = http.client.HTTPConnection('metrics-service-api', 80); c.request('POST', '/v1/admin/purge', json.dumps({'scope':'all'}), {'Content-Type':'application/json'}); print(c.getresponse().status)")
[[ "$code" == 400 ]] && ok "purge without confirmation: 400 (NOT executed)" || bad "purge without confirmation answered $code"
code=$(KS exec si9-drv -- python -c "
import http.client
c = http.client.HTTPConnection('metrics-service-api', 80); c.request('POST', '/v1/admin/resync', '{}', {'Content-Type':'application/json'}); print(c.getresponse().status)")
[[ "$code" == 202 ]] && ok "resync accepted (202)" || bad "resync $code"
finish
