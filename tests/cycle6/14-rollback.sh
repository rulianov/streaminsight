#!/usr/bin/env bash
# 7.10 Rollback. (1) Route rollback: route.enabled=false and dbRoute.enabled=false return the 5 paths to legacy-core (no X-Served-By; the monolith's own list is served;
# service ids give legacy's 404; queued service rows are still processed because the worker does not depend on the route); re-enabled afterwards (a TRAP
# re-enables both if the script dies while they are off). A 5 rps loop of the list and a legacy id runs through the whole toggle: no non-2xx, no dropped request.
# (2) A rolling update (pod-template annotation) and `helm rollback` under a 5 rps loop of GET /api/analyses?limit=200 + GET /api/analysis/<P id> + GET /api/analysis/<L id>
# through the gateway: no non-2xx and no dropped request. Mutates the release (restored).
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; tools_start >/dev/null
RPS="${RPS:-5}"; W=$(mktemp -d); GIN="http://traefik.kube-system.svc.cluster.local"
served() { curl -sI --max-time 15 "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
img=$(img_of); repo="${img%:*}"; tag="${img##*:}"
H() { HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/ts-analysis" --reset-then-reuse-values --set image.repository="$repo" --set image.tag="$tag" "$@"; }
ROUTES_OFF=0
restore_routes() {
  if [[ "$ROUTES_OFF" == 1 ]]; then echo "restoring route.enabled=true dbRoute.enabled=true"; H --set route.enabled=true --set dbRoute.enabled=true --wait --timeout 180s >/dev/null 2>&1 && ROUTES_OFF=0; fi
  rm -rf "$W"; cleanup
}
trap 'tools_stop; restore_routes' EXIT; trap 'exit 130' INT TERM
pid=$(analyze P "$S1"); wait_analysis P "$pid" && ok "P analysis $pid for the checks" || bad "P analysis"; lid=17
start_loop() { # <tag> <path>... : in-cluster loop at $RPS rps until stop_loop <tag>; result JSON in $W/loop.<tag>
  local tag="$1"; shift; KI exec "$TOOLS_POD" -- rm -f "/tmp/stop-$tag"
  ( KI exec -i "$TOOLS_POD" -- python - "$(jq -cn --arg b "$GIN" --argjson p "$(printf '%s\n' "$@" | jq -R . | jq -sc .)" --arg s "/tmp/stop-$tag" --argjson r "$RPS" '{base:$b,paths:$p,threads:2,duration:1500,rps:$r,timeout:15,stop_file:$s}')" < "$CDIR/loadgen.py" > "$W/loop.$tag" 2>&1 ) &
  echo $! > "$W/loop.$tag.pid"; sleep 3
}
stop_loop() { local tag="$1"; KI exec "$TOOLS_POD" -- touch "/tmp/stop-$tag"; wait "$(cat "$W/loop.$tag.pid")" 2>/dev/null; }
# ---- (1) routes off/on under a 5 rps loop of calls that are 2xx on both owners ----
[[ "$(served "/api/analysis/$pid")" == ts-analysis ]] && ok "routes on: ts-analysis serves /api/analysis/$pid" || bad "route not serving before the test"
start_loop toggle "/api/analyses?limit=200" "/api/analysis/$lid"
ROUTES_OFF=1; H --set route.enabled=false --set dbRoute.enabled=false --wait --timeout 180s >/dev/null && ok "helm upgrade route.enabled=false dbRoute.enabled=false" || bad "upgrade failed"
sleep 8
for p in /api/analyses "/api/analyses?limit=200" "/api/analysis/$lid" "/api/analysis/$lid/psi.xml" /api/analyze /api/database; do
  [[ -z "$(served "$p")" ]] && ok "routes off: ${p:0:45} served by legacy-core (no X-Served-By)" || bad "routes off: $p still served by $(served "$p")"
done
curl -s "$G/api/analyses?limit=5000" > "$W/gl"; curl -s "$L/api/analyses?limit=5000" > "$W/ll"; curl -s "$G/api/analyses?limit=5000" > "$W/gl2"
{ cmp -s "$W/gl" "$W/ll" || cmp -s "$W/gl2" "$W/ll"; } && ok "routes off: the gateway list is the monolith's own list (service rows invisible)" || { bad "routes off: gateway list differs from legacy's ($(jq -c 'map(.id)' "$W/gl" | cut -c1-120) vs $(jq -c 'map(.id)' "$W/ll" | cut -c1-120))"; }
c=$(curl -s -o "$W/b" -w '%{http_code}' "$G/api/analysis/$pid"); [[ "$c" == 404 ]] && ok "routes off: a service id gives legacy's 404 ($(cat "$W/b"))" || bad "routes off: service id -> $c"
c=$(curl -s -o "$W/b" -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$G/api/analyze"); [[ "$c" == 400 ]] && ok "routes off: POST /api/analyze {} answers 400 from legacy" || bad "routes off: POST analyze $c"
# a service row queued while the routes are off is still processed (submitted straight to the Service)
q=$(analyze P "$S1"); wait_analysis P "$q" 120 && ok "routes off: an analysis submitted to the Service completes (worker independent of the routes)" || bad "routes off: queued row not processed"
# legacy still analyses on its own and shows it
lq=$(curl -s -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$S1\"}" "$G/api/analyze" | jq -r .analysis_id); [[ "$lq" -lt 1000000 && -n "$lq" ]] && { track L "$lq"; ok "routes off: POST /api/analyze through the gateway creates a LEGACY analysis (id $lq)"; } || bad "routes off: gateway analyze -> '$lq'"
wait_analysis L "$lq" 120 >/dev/null
H --set route.enabled=true --set dbRoute.enabled=true --wait --timeout 180s >/dev/null && ROUTES_OFF=0; sleep 8
[[ "$(served "/api/analysis/$pid")" == ts-analysis && "$(served /api/analyses)" == ts-analysis && "$(served /api/database)" == ts-analysis ]] && ok "routes back on: the service serves all 5 paths again" || bad "routes did not come back"
[[ "$(curl -s "$G/api/analyses?limit=5000" | jq --argjson i "$q" '[.[]|select(.id==$i)]|length')" == 1 ]] && ok "service rows (including the one created while the routes were off) are visible again" || bad "service rows missing after the routes came back"
sleep 6; stop_loop toggle; res=$(tail -1 "$W/loop.toggle"); echo "  in-cluster loop during the route toggle: $res"
[[ "$(echo "$res" | jq -r '.requests > 100 and .errors == 0')" == true ]] && ok "no non-2xx and no dropped request while the routes were switched off and on ($(echo "$res" | jq -r '"\(.requests) requests at '"$RPS"' rps, p95 \(.p95_ms) ms, max \(.max_ms) ms"'))" || bad "failed requests during the route toggle: $res"
# ---- (2) rolling update + helm rollback under load ----
start_loop update "/api/analyses?limit=200" "/api/analysis/$pid" "/api/analysis/$lid"
prev=$(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(json.load(sys.stdin)[-1]["revision"])')
H --set-string podAnnotations.rollout="rb-$(date +%s)" --wait --timeout 300s >/dev/null && ok "upgrade to revision $((prev+1)) (rolling update under load)" || bad "upgrade failed"
sleep 3; t0=$(date +%s)
HELM rollback "$HELM_RELEASE" "$prev" --wait --timeout 300s >/dev/null && ok "helm rollback to revision $prev" || bad "helm rollback failed"
echo "rollback took $(( $(date +%s) - t0 )) s"
sleep 5; stop_loop update; res=$(tail -1 "$W/loop.update"); echo "  in-cluster loop during the rolling update and rollback: $res"
[[ "$(echo "$res" | jq -r '.requests > 100 and .errors == 0')" == true ]] && ok "no non-2xx and no dropped request during the rolling update and the rollback ($(echo "$res" | jq -r '"\(.requests) requests, p95 \(.p95_ms) ms, max \(.max_ms) ms"'), $RPS rps over 3 request types)" || bad "failed requests during the update/rollback: $res"
[[ "$(served "/api/analysis/$pid")" == ts-analysis ]] && ok "ts-analysis serving after the rollback" || bad "ts-analysis not serving after the rollback"
KI rollout status deploy/ts-analysis-api --timeout=120s >/dev/null && ok "ts-analysis-api rollout complete" || bad "ts-analysis-api not ready"
n=$(KI get scaledjob -o name | grep -c ts-analysis-worker); [[ "$n" == 1 ]] && ok "ScaledJob present after the rollback" || bad "ScaledJobs: $n"
[[ "$(img_of)" == "$img" ]] && ok "same image after the rollback ($tag)" || bad "image changed: $(img_of)"
[[ "$(KI get httproute ts-analysis -o jsonpath='{.spec.rules[0].matches[0].path.value}')" == /api/analyze && "$(KI get httproute ts-analysis-db -o jsonpath='{.spec.rules[0].matches[0].path.value}')" == /api/database ]] && ok "both HTTPRoutes present" || bad "routes missing"
echo "  helm history: $(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(", ".join("%s:%s"%(r["revision"],r["status"]) for r in json.load(sys.stdin)[-5:]))')"
finish
