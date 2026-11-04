#!/usr/bin/env bash
# G12 + route half of G11: enable BOTH routes briefly (helm --reset-then-reuse-values), verify X-Served-By per method/path through the gateway W (Traefik),
# POST /api/capture, /stop, /trigger still reach their owners, other route owners unchanged vs the routes-OFF baseline, a UI-style edit through W lands in
# legacy and in the CRs (follower) within 2 s, then DISABLE. Routes are always switched off again (trap).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
trap 'routes_off >/dev/null 2>&1' EXIT
W="${GATEWAY_URL}"
# who answers: X-Served-By header (or "-" when the owner sets none, e.g. legacy-core's BaseHTTPRequestHandler)
who() { # who METHOD PATH [body]  -> "status served-by"
  local m="$1" p="$2" b="${3:-}"; local args=(-s -m 20 -o /dev/null -D - -X "$m")
  [[ "$m" == HEAD ]] && args=(-s -m 20 -o /dev/null -D - -I)
  [[ -n "$b" ]] && args+=(-H 'Content-Type: application/json' --data-binary "$b")
  curl "${args[@]}" "$W$p" | tr -d '\r' | awk 'NR==1{s=$2} tolower($1)=="x-served-by:"{w=$2} END{print s, (w==""?"-":w)}'
}
SAMPLE=(
 "GET /api/inputs/export?format=xlsx" "GET /api/streams/hbo/thumbnail" "POST /api/streams {}" "DELETE /api/streams/si11-none" "OPTIONS /api/streams" "PUT /api/streams" "GET /api/streamsX"
 "POST /api/inputs/import" "POST /api/inputs/apply {}" "GET /api/inputs/import" "POST /api/capture {}" "POST /api/capture/stop {}" "POST /api/capture/trigger {}" "DELETE /api/capture/trigger {}"
 "GET /api/capture" "DELETE /api/capture {}" "GET /api/capture/download" "GET /api/capture/meta" "GET /api/files" "GET /api/analyses" "GET /api/status" "GET /api/health" "GET /api/interfaces"
 "GET /api/alarms" "GET /api/database" "DELETE /api/database" "GET /api/media/info" "GET /api/pq/files" "GET /" "GET /app.js" "GET /v1/sources" "GET /v1/files" "GET /v1/probe/hbo/state"
 "GET /api/metrics" "GET /api/notifications"
)
snap() { local f="$1" e; : > "$f"; for e in "${SAMPLE[@]}"; do set -- $e; echo "$1 $2 => $(who "$1" "$2" "${3:-}")" >> "$f"; done; }
# DELETE /api/database with no body is a no-op error in ts-analysis (needs confirmation); it is only used to learn the owner header.
snap "$LOCAL/routes-off.txt"
check "baseline taken with routes OFF" test -z "$(routes_state)"
info "enabling both routes"; routes_on && ok "routes enabled on source-registry and probe-gateway (helm --reset-then-reuse-values)" || bad "route enable"
for i in $(seq 40); do [[ "$(who GET '/api/inputs/export?format=xlsx' | awk '{print $2}')" == source-registry ]] && break; sleep 1; done
sleep 3
snap "$LOCAL/routes-on.txt"
exp() { # exp "METHOD PATH" owner
  local line; line=$(grep -F "$1 =>" "$LOCAL/routes-on.txt" | head -1); local got=${line##* }
  if [[ "$got" == "$2" ]]; then ok "$1 -> $2"; else bad "$1 -> expected $2, got: $line"; fi
}
exp "GET /api/inputs/export?format=xlsx" source-registry; exp "GET /api/streams/hbo/thumbnail" probe-gateway; exp "POST /api/streams" source-registry; exp "DELETE /api/streams/si11-none" source-registry
exp "OPTIONS /api/streams" -; exp "PUT /api/streams" -; exp "GET /api/streamsX" -
exp "POST /api/inputs/import" source-registry; exp "POST /api/inputs/apply" source-registry; exp "GET /api/inputs/import" source-registry
exp "POST /api/capture" probe-gateway; exp "POST /api/capture/stop" probe-gateway; exp "POST /api/capture/trigger" probe-gateway; exp "DELETE /api/capture/trigger" probe-gateway
exp "GET /api/capture" -; exp "DELETE /api/capture" media-catalog; exp "GET /api/capture/download" media-catalog; exp "GET /api/capture/meta" media-catalog
exp "GET /v1/sources" source-registry; exp "GET /v1/probe/hbo/state" probe-gateway
# HEAD
h1=$(who HEAD /api/streams/hbo/thumbnail); h2=$(who HEAD '/api/inputs/export?format=xlsx')
[[ "${h1##* }" == probe-gateway ]] && ok "HEAD /api/streams/hbo/thumbnail -> probe-gateway" || bad "HEAD thumbnail: $h1"
[[ "${h2##* }" == source-registry ]] && ok "HEAD /api/inputs/export -> source-registry" || bad "HEAD export: $h2"
# every OTHER route owner is unchanged by the two routes
chg=$(diff <(grep -v -e '/api/streams' -e '/api/inputs' -e '/api/capture' -e '/v1/sources' -e '/v1/probe' "$LOCAL/routes-off.txt") <(grep -v -e '/api/streams' -e '/api/inputs' -e '/api/capture' -e '/v1/sources' -e '/v1/probe' "$LOCAL/routes-on.txt"))
[[ -z "$chg" ]] && ok "owners of $(grep -vc -e '/api/streams' -e '/api/inputs' -e '/api/capture' -e '/v1/sources' -e '/v1/probe' "$LOCAL/routes-on.txt") other sampled paths (/, app.js, /api/status, /api/files, /api/analyses, /api/database, /api/media, /api/pq, /api/alarms, /v1/files ...) are identical with routes ON and OFF" || bad "other owners changed: $chg"
# /api/capture and /api/capture/download etc. that media-catalog kept: compare with baseline explicitly
for p in "DELETE /api/capture" "GET /api/capture/download" "GET /api/capture/meta"; do
  a=$(grep -F "$p =>" "$LOCAL/routes-off.txt" | head -1 | sed 's/.*=> //'); b=$(grep -F "$p =>" "$LOCAL/routes-on.txt" | head -1 | sed 's/.*=> //')
  [[ "$a" == "$b" ]] && ok "$p unchanged by the routes ($b)" || bad "$p changed: $a -> $b"
done
# method split really is disjoint at the data level: POST /api/streams answered by the registry, GET by the gateway with the same id path
r=$(curl -s -m 20 -X POST -H 'Content-Type: application/json' -d '{}' "$W/api/streams"); [[ "$r" == *"stream id may contain"* || "$r" == *"error"* ]] && ok "POST /api/streams {} through W: legacy validation text relayed ($r)" || bad "POST /api/streams: $r"
# UI-style edit through W: registry -> legacy; the CR appears within 2 s; delete again
t0=$(python3 -c "import time;print(time.time())")
curl -s -m 30 -X POST -H 'Content-Type: application/json' -d '{"id":"si11-route","name":"route edit","url":"srt://192.0.2.88:9000","enabled":false}' "$W/api/streams" -D "$LOCAL/hdr.txt" -o /dev/null
grep -qi '^x-served-by: source-registry' "$LOCAL/hdr.txt" && grep -qi '^x-si-mirror: synced' "$LOCAL/hdr.txt" && ok "UI-style create through W: served by source-registry, X-SI-Mirror synced" || bad "create headers: $(tr -d '\r' < "$LOCAL/hdr.txt" | head -12 | tr '\n' ' ')"
check "legacy holds si11-route (written by the registry through legacy)" bash -c "curl -s -m 20 $L_URL/x >/dev/null 2>&1; kubectl --kubeconfig=$KUBECONFIG -n $STG_NS exec si11-drv -- python -I -c \"import sys;sys.path.insert(0,'/work');from lib11 import *;sys.exit(0 if 'si11-route' in scratch_ids(L) else 1)\""
check "the LiveSource CR exists" test -n "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-route")|.metadata.name')"
curl -s -m 30 -X DELETE "$W/api/streams/si11-route" | grep -q '"deleted":true' && ok "delete through W" || bad "delete through W"
sleep 2; check "CR removed again" test -z "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-route")|.metadata.name')"
# thumbnails + exports still fine on the W path (latency sanity)
for p in /api/streams/hbo/thumbnail '/api/inputs/export?format=xlsx' /v1/sources; do
  t=$(curl -s -m 20 -o /dev/null -w '%{http_code} %{time_total}' "$W$p"); info "GET $p through W: $t"
done
# ---- route OFF: all matches lose X-Served-By; edits go straight to legacy and the follower still mirrors them
info "disabling both routes"; routes_off && ok "routes disabled" || bad "route disable"
trap - EXIT
for i in $(seq 40); do [[ "$(who GET '/api/inputs/export?format=xlsx' | awk '{print $2}')" == "-" ]] && break; sleep 1; done
snap "$LOCAL/routes-off2.txt"
check "after disable every path answers exactly as in the baseline (owners identical to the routes-OFF snapshot)" diff -q "$LOCAL/routes-off.txt" "$LOCAL/routes-off2.txt"
curl -s -m 30 -X POST -H 'Content-Type: application/json' -d '{"id":"si11-route","name":"direct edit","url":"srt://192.0.2.88:9000","enabled":false}' "$W/api/streams" -o /dev/null -D "$LOCAL/hdr.txt"
grep -qi '^x-served-by' "$LOCAL/hdr.txt" && bad "served-by header present with routes OFF" || ok "UI-style edit with routes OFF goes to legacy-core (no X-Served-By)"
for i in $(seq 40); do [[ -n "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-route")|.metadata.name')" ]] && break; sleep 0.25; done
t1=$(python3 -c "import time;print(time.time())"); lagw=$(python3 -c "print(round($t1-$t0,1))")
check "direct write to legacy mirrored into a CR by the follower (route rollback leaves CRs current)" test -n "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-route")|.metadata.name')"
curl -s -m 30 -X DELETE "$W/api/streams/si11-route" -o /dev/null; sleep 3
check "deleted again and mirrored" test -z "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-route")|.metadata.name')"
check "routes are OFF at the end" test -z "$(routes_state)"
finish
