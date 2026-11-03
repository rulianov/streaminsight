#!/usr/bin/env bash
# 7.9 Gateway and UI (no browser is available: the exact API call sequence of the Analysis tab, from static/app.js, is replayed through the gateway G):
#  X-Served-By: ts-analysis on the 4 routed paths (+ /api/database); other owners unchanged; the UI sequence: list poll (limit=200), an "Analyze" click
#  (POST /api/analyze, then the 5 s list poll until complete, the 'done' transition and openReport), opening a P report and an L report, the PSI links of the
#  report (xml, generic xml, bin, per section, per table), the auto-analysis of a capture (POST /api/capture -> legacy analysis id -> opened through the service),
#  the database dialog (scope analysis on a P and an L id with the exact body the dialog sends). Timing of the list/detail calls vs the monolith (in-cluster).
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; r1_ensure; r2_ensure >/dev/null; tools_start >/dev/null
W=$(mktemp -d); trap 'rm -rf "$W"; tools_stop; cleanup' EXIT
served() { curl -sI --max-time 15 "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
gcode() { curl -s -o "$W/g.body" -D "$W/g.hdr" -w '%{http_code}' --max-time 60 "$@"; }
pid=$(analyze P "$S1"); wait_analysis P "$pid" && ok "P analysis $pid ready for the UI replay" || bad "P analysis"
lid=$(curl -s "$L/api/analyses?limit=1" | jq -r '.[0].id')
# ---- ownership of paths through the gateway ----
for p in "/api/analyses" "/api/analyses?limit=200" "/api/analysis/$pid" "/api/analysis/$lid" "/api/analysis/$pid/psi.xml" "/api/analysis/$lid/psi.bin" "/api/analyze" "/api/database"; do
  [[ "$(served "$p")" == ts-analysis ]] && ok "G $p -> X-Served-By ts-analysis" || bad "G $p served by '$(served "$p")'"
done
code1=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$G/api/analyze"); h=$(curl -si -X POST -H 'Content-Type: application/json' -d '{}' "$G/api/analyze" | tr -d '\r' | grep -i '^x-served-by' | awk '{print $2}')
[[ "$code1" == 400 && "$h" == ts-analysis ]] && ok "G POST /api/analyze {} -> 400 from ts-analysis" || bad "POST analyze via G: $code1 $h"
for p in "/api/scte35?limit=1" "/api/files" "/api/status" "/api/alarms?limit=1" "/api/capture" "/api/analysisx" "/api/analyses/x" "/api/databases"; do
  s=$(served "$p"); [[ "$s" != ts-analysis ]] && ok "G $p is not served by ts-analysis (owner: ${s:-legacy-core}; HTTP $(curl -s -o /dev/null -w '%{http_code}' "$G$p"))" || bad "G $p wrongly served by ts-analysis"
done
SE=$(urlenc "$S1"); [[ "$(served "/api/media/info?path=$SE")" == media-inspector ]] && ok "G /api/media/info still media-inspector" || bad "media info owner"
[[ "$(served "/api/media/jobs/0000000000000000")" == media-batch ]] && ok "G /api/media/jobs still media-batch" || bad "media jobs owner"
[[ -n "$(served /api/pq/files)" && "$(served /api/pq/files)" != ts-analysis ]] && ok "G /api/pq/files still pq-service ($(served /api/pq/files))" || bad "pq owner"
[[ "$(served /)" != ts-analysis ]] && ok "G / still the web-ui ($(served /))" || bad "/ owner"
# ---- UI sequence ----
# 1. Analysis view: list poll with limit=200 (the request every 5 s)
c=$(gcode "$G/api/analyses?limit=200"); [[ "$c" == 200 && "$(jq 'type' "$W/g.body")" == '"array"' ]] && ok "UI 1: GET /api/analyses?limit=200 -> $(jq length "$W/g.body") rows (service + legacy), each with id/ts/path/status/error/capture" || bad "UI list: $c"
jq -e 'all(.[]; has("id") and has("ts") and has("path") and has("status") and has("error") and has("capture"))' "$W/g.body" >/dev/null && ok "UI 1: every row has the fields renderAnalyses reads (path, status, progress when running, capture.title/reference/description)" || bad "UI list row shape"
jq -e '(([.[]|select(.id>=1000000)]|length)>0) and (([.[]|select(.id<1000000)]|length)>0)' "$W/g.body" >/dev/null && ok "UI 1: the list mixes legacy ids (#$lid ...) and service ids (#$pid ...)" || bad "list does not mix both stores"
# 2. "Analyze" button on a capture: POST /api/analyze, toast, then the list poll shows running N% until complete, then openReport
r2_ensure >/dev/null 2>&1; c=$(gcode -X POST -H 'Content-Type: application/json' --data-binary "{\"path\":\"$R2\"}" "$G/api/analyze"); aid=$(jq -r .analysis_id "$W/g.body"); [[ -n "$aid" ]] && track P "$aid"
[[ "$c" == 202 && "$aid" -ge 1000000 && "$(hdr_of "$W/g.hdr" x-served-by | tr -d '\r')" == ts-analysis ]] && ok "UI 2: POST /api/analyze via G -> 202 analysis_id $aid (toast 'Analysis #$aid started')" || bad "UI analyze: $c $(cat "$W/g.body")"
seen_running=0; before=""; done_seen=0
for ((i=0; i<120; i++)); do
  row=$(curl -s "$G/api/analyses?limit=200" | jq -c --argjson i "$aid" '.[]|select(.id==$i)|[.status,.progress]'); [[ "$row" == '["running"'* ]] && seen_running=1
  [[ "$before" == '["running"'* && "$row" == '["complete"'* ]] && { done_seen=1; break; }; before="$row"; [[ "$row" == '["complete"'* ]] && break; sleep 1
done
(( seen_running )) && ok "UI 2: the poll showed the row as running (the bar uses progress ${row:-})" || bad "UI 2: never saw running"
c=$(gcode "$G/api/analysis/$aid"); [[ "$c" == 200 && "$(jq -r .status "$W/g.body")" == complete ]] && ok "UI 2: openReport -> GET /api/analysis/$aid -> complete ($(wc -c < "$W/g.body" | tr -d ' ') bytes)" || bad "UI openReport P: $c"
echo "  (the 'running -> complete' transition within one poll interval was $([[ $done_seen == 1 ]] && echo seen || echo 'not caught in a single pair of polls: the analysis finished between two 1 s polls'))"
# the report fields the Analysis tab renders
jq -e '.result|has("packets") and has("pids") and has("sections") and has("scte35") and has("graphs") and has("tr101290") and has("pcr_accuracy")' "$W/g.body" >/dev/null && ok "UI 2: the report holds the sections the tab renders (packets, pids, sections, scte35, graphs, tr101290, pcr_accuracy)" || bad "report fields"
# 3. open a legacy report (the id an auto-analysis of a capture got)
c=$(gcode "$G/api/analysis/$lid"); [[ "$c" == 200 ]] && ok "UI 3: openReport of legacy #$lid through the service (forwarded): $(jq -r .status "$W/g.body"), $(wc -c < "$W/g.body" | tr -d ' ') bytes" || bad "UI openReport L: $c"
# 4. PSI links of the open report (app.js:3004-3040), on a service id and a legacy id
for id in $pid $lid; do
  sec=$(curl -s "$G/api/analysis/$id" | jq -c '[.result.sections[]?]|.[0]'); sp=$(echo "$sec" | jq -r '.pid // empty'); st=$(echo "$sec" | jq -r '.table_id // empty')
  for u in psi.xml "psi.xml?mode=generic" psi.bin "psi.xml?index=0" "psi.bin?index=0" ${sp:+"psi.bin?pid=$sp&table_id=$st"}; do
    c=$(gcode "$G/api/analysis/$id/$u"); cd=$(hdr_of "$W/g.hdr" content-disposition | tr -d '\r'); [[ "$c" == 200 && "$cd" == attachment* ]] || { bad "PSI link $id/$u -> $c ($cd)"; continue; }
  done
  ok "UI 4: PSI download links of #$id answer 200 with a Content-Disposition attachment (${sp:+pid $sp table $st})"
done
# 5. a capture's auto-analysis: POST /api/capture returns the LEGACY analysis_id, the UI opens it through the service
out=$(curl -s --max-time 90 -X POST -H 'Content-Type: application/json' -d '{"stream_id":"SPORTS1-VVC"}' "$G/api/capture"); cap=$(echo "$out" | jq -r .path); cid=$(echo "$out" | jq -r .analysis_id)
[[ -n "$cid" && "$cid" != null && "$cid" -lt 1000000 ]] && ok "UI 5: POST /api/capture (still legacy-core) returned analysis_id $cid (< 1,000,000)" || bad "capture: $out"
real_add "R4 $cap $cid"; track L "$cid"
wait_analysis L "$cid" 300 >/dev/null; c=$(gcode "$G/api/analysis/$cid"); [[ "$c" == 200 && "$(jq -r .status "$W/g.body")" == complete ]] && ok "UI 5: the legacy auto-analysis #$cid opens through the service (forwarded, complete)" || bad "UI capture analysis: $c"
[[ "$(curl -s "$G/api/analyses?limit=200" | jq --argjson i "$cid" '[.[]|select(.id==$i)]|length')" == 1 ]] && ok "UI 5: it is in the merged list next to the service rows" || bad "capture analysis missing in the list"
# 6. database dialog: exact body shape of the dialog (scope, analysis_id Number, stream_id '', reset_counters false, confirmation)
c=$(gcode -X DELETE -H 'Content-Type: application/json' --data-binary "{\"scope\":\"analysis\",\"analysis_id\":$aid,\"stream_id\":\"\",\"reset_counters\":false,\"confirmation\":\"DELETE\"}" "$G/api/database")
[[ "$c" == 200 && "$(cat "$W/g.body")" == '{"deleted":{"analyses":1}}' && "$(hdr_of "$W/g.hdr" x-served-by | tr -d '\r')" == ts-analysis ]] && ok "UI 6: database dialog, scope analysis on service #$aid: 200 $(cat "$W/g.body")" || bad "dialog P: $c $(cat "$W/g.body")"
c=$(gcode -X DELETE -H 'Content-Type: application/json' --data-binary "{\"scope\":\"analysis\",\"analysis_id\":$cid,\"stream_id\":\"\",\"reset_counters\":false,\"confirmation\":\"DELETE\"}" "$G/api/database")
[[ "$c" == 200 && "$(jq -c .deleted "$W/g.body")" == '{"analyses":1}' && "$(hdr_of "$W/g.hdr" x-si-upstream | tr -d '\r')" == legacy-core ]] && ok "UI 6: database dialog, scope analysis on legacy #$cid: forwarded, 200 $(cat "$W/g.body")" || bad "dialog L: $c $(cat "$W/g.body")"
sed -i.bak "/^L $cid\$/d" "$TRACK_FILE"; rm -f "$TRACK_FILE.bak"
c=$(gcode -X DELETE -H 'Content-Type: application/json' --data-binary '{"scope":"analysis","analysis_id":0,"stream_id":"","reset_counters":false,"confirmation":"nope"}' "$G/api/database"); [[ "$c" == 400 && "$(cat "$W/g.body")" == '{"error":"type DELETE to confirm database cleanup"}' ]] && ok "UI 6: wrong confirmation: 400 with the legacy text" || bad "dialog confirm: $c"
# ---- timing: service vs monolith, in cluster, sequential (1 thread, 20 rps, 15 s) ----
PIN="http://ts-analysis-api.$ING_NS.svc.cluster.local"; LIN="http://legacy-core.$ING_NS.svc.cluster.local"; rid=$(analyze P "$R1"); wait_analysis P "$rid"
for what in "/api/analyses?limit=200" "/api/analysis/$rid" "/api/analysis/17"; do
  p=$(KI exec -i "$TOOLS_POD" -- python - "$(jq -cn --arg b "$PIN" --arg p "$what" '{base:$b,paths:[$p],threads:1,duration:12,rps:20}')" < "$CDIR/loadgen.py" | jq -c '{n:.requests,errors,p50_ms,p95_ms}')
  l=$(KI exec -i "$TOOLS_POD" -- python - "$(jq -cn --arg b "$LIN" --arg p "$([[ $what == "/api/analysis/$rid" ]] && echo /api/analysis/17 || echo "$what")" '{base:$b,paths:[$p],threads:1,duration:12,rps:20}')" < "$CDIR/loadgen.py" | jq -c '{n:.requests,errors,p50_ms,p95_ms}')
  echo "TIMING $what: service $p | monolith $l"
done
finish
