#!/usr/bin/env bash
# Through the Gateway: /api/pq/* is served by pq-service, everything else still by legacy-core; the Picture quality
# tab's API calls work end to end (submit a tiny job, list, CSV, delete). Optional browser pass: CHROME_CHECK=1.
source "$(dirname "$0")/common.sh"
media_ensure
served() { curl -sI --max-time 15 "$GATEWAY_URL$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
a=$(KI get httproute pq-service -o jsonpath='{.status.parents[0].conditions[?(@.type=="Accepted")].status}' 2>/dev/null)
[[ "$a" == "True" ]] && ok "HTTPRoute pq-service Accepted" || bad "HTTPRoute pq-service Accepted = ${a:-unknown}"
lp=$(KI get httproute legacy-core -o jsonpath='{.spec.rules[0].matches[0].path.type} {.spec.rules[0].matches[0].path.value}')
[[ "$lp" == "PathPrefix /" ]] && ok "legacy-core route untouched" || bad "legacy-core route changed: $lp"
pp=$(KI get httproute pq-service -o jsonpath='{.spec.rules[0].matches[0].path.type} {.spec.rules[0].matches[0].path.value}')
[[ "$pp" == "PathPrefix /api/pq" ]] && ok "pq-service route is PathPrefix /api/pq" || bad "pq-service route: $pp"
for p in /api/pq/files /api/pq/jobs "/api/pq/probe?path=$REF"; do
  [[ "$(served "$p")" == "pq-service" ]] && ok "$p served by pq-service" || bad "$p not served by pq-service (header '$(served "$p")')"
done
for p in /api/status /api/health /api/files /api/pqx /; do
  s=$(served "$p"); [[ "$s" != "pq-service" ]] && ok "$p not served by pq-service ($(code "$GATEWAY_URL$p"))" || bad "$p served by pq-service"
done
# End to end through the Gateway (what the UI does), with a short job.
body=$(body_one false ',"max_duration_s":5')
r=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "$body" "$GATEWAY_URL/api/pq/jobs"); id=$(echo "$r" | jq -r '.[0].id // empty')
[[ -n "$id" ]] && { ok "POST via Gateway -> job $id"; } || { bad "POST via Gateway failed: $r"; finish; exit 1; }
trap 'curl -s -o /dev/null -X DELETE "$GATEWAY_URL/api/pq/jobs/$id"; cleanup' EXIT
for ((i=0; i<JOB_TIMEOUT; i++)); do s=$(curl -s "$GATEWAY_URL/api/pq/jobs/$id" | jq -r .status); [[ "$s" == complete || "$s" == failed ]] && break; sleep 1; done
[[ "$s" == "complete" ]] && ok "job complete (progress visible via Gateway)" || bad "job ended as $s"
curl -s "$GATEWAY_URL/api/pq/jobs/$id" | jq -e '.result.frames.vmaf|length>0' >/dev/null && ok "result with per-frame data (View graph)" || bad "no result data"
hdr=$(curl -sI --max-time 15 "$GATEWAY_URL/api/pq/jobs/$id/csv" | tr -d '\r'); curl -s "$GATEWAY_URL/api/pq/jobs/$id/csv" | head -1 | grep -q '^output_time_s,reference_time_s' && ok "CSV via Gateway has the header row" || bad "CSV header wrong"
[[ "$(curl -s -X DELETE "$GATEWAY_URL/api/pq/jobs/$id")" == "{\"deleted\":\"$id\"}" ]] && ok "DELETE via Gateway" || bad "DELETE via Gateway failed"
# The UI itself (web-ui static + app.js) still loads; the Picture quality tab exists.
# Fetch first, then grep: `curl | grep -q` under pipefail fails with curl exit 23 when grep exits early.
page=$(curl -s --max-time 15 "$GATEWAY_URL/")
grep -q 'data-view="quality">Picture quality<' <<<"$page" && ok "UI has the Picture quality tab" || bad "Picture quality tab not found in index.html"
if [[ "${CHROME_CHECK:-0}" == "1" ]] && node -e "require('puppeteer')" 2>/dev/null; then
  node "$ROOT/tests/cycle1/console-errors.js" "$GATEWAY_URL" "$(curl -s "$GATEWAY_URL/" | grep -Eo 'data-view="[^"]+"' | sed -E 's/data-view="//; s/"$//' | sort -u | tr '\n' ' ')" \
    && ok "no console errors on any tab" || bad "console errors in a tab"
else echo "MANUAL: open $GATEWAY_URL, Picture quality tab: files listed, submit, progress, View (graph), CSV, delete."; fi
finish
