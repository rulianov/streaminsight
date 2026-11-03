#!/usr/bin/env bash
# 6.9 Rollback. (1) Route rollback: route.enabled=false returns the five paths to legacy-core (no X-Served-By; an audio job still
# runs end to end through the Gateway); the route is re-enabled afterwards. (2) A rolling update (pod-template annotation) and
# `helm rollback` under a request loop (RPS, default 5) on a completed job via the Gateway: no non-2xx and no dropped request.
# Mutates the release (restored at the end). A trap re-enables the route if the script dies while it is disabled.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
RPS="${RPS:-5}"; G="$GATEWAY_URL"
served() { curl -sI --max-time 15 "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
img=$(KI get deploy media-batch-api -o jsonpath='{.spec.template.spec.containers[0].image}'); repo="${MB_IMAGE_REPO:-${img%:*}}"; tag="${MB_IMAGE_TAG:-${img##*:}}"
H() { HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-batch" --reset-then-reuse-values --set image.repository="$repo" --set image.tag="$tag" "$@"; }
ROUTE_OFF=0
restore_route() {
  if [[ "$ROUTE_OFF" == 1 ]]; then echo "restoring route.enabled=true"; H --set route.enabled=true --wait --timeout 180s >/dev/null 2>&1 && ROUTE_OFF=0; fi
  cleanup
}
trap restore_route EXIT; trap 'exit 130' INT TERM
z64=0000000000000000000000000000000000000000000000000000000000000000
# a completed job to poll during the rollout
r=$(submit M /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"search_s\":$(python3 -c "import random;print(round(random.uniform(10,19),3))")}"); K0=$(echo "$r" | jq -r .key)
wait_job M "$K0" >/dev/null && ok "a completed job exists for the request loop ($K0)" || { bad "no completed job"; finish; exit 1; }
# (1) route
[[ "$(served "/api/media/jobs/$z64")" == media-batch ]] && ok "route on: media-batch serves /api/media/jobs" || bad "route not serving before the test"
ROUTE_OFF=1; H --set route.enabled=false --wait --timeout 180s >/dev/null && ok "helm upgrade route.enabled=false" || bad "upgrade failed"
sleep 8
for p in "/api/media/jobs/$z64" "/api/audio?path=$AUS" "/api/media/captions/a/b/c"; do [[ -z "$(served "$p")" ]] && ok "route off: $p served by legacy-core (no X-Served-By)" || bad "route off: $p still served by media-batch"; done
code_off=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$G/api/media/align"); [[ "$code_off" == 400 ]] && ok "route off: POST /api/media/align answers 400 from legacy" || bad "route off: POST align -> $code_off"
# an audio job runs against legacy through the Gateway (what the UI would do); the legacy cache file is tracked for cleanup
KI exec deploy/legacy-core -c legacy-core -- touch "$AUS"
st=$(curl -s -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$AUS\",\"force\":true}" "$G/api/audio"); track L "$(echo "$st" | jq -r .key)"
for ((i=0; i<90; i++)); do s=$(curl -s "$G/api/audio?path=$(python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$AUS")" | jq -r .status); [[ "$s" == complete || "$s" == failed ]] && break; sleep 1; done
[[ "$s" == complete ]] && ok "route off: the Audio tab flow completes against legacy-core" || bad "route off: audio ended as $s"
H --set route.enabled=true --wait --timeout 180s >/dev/null && ROUTE_OFF=0; sleep 8
[[ "$(served "/api/media/jobs/$z64")" == media-batch ]] && ok "route back on" || bad "route did not come back"
# (2) rolling update + helm rollback under load
LOAD_LOG=$(mktemp)
( gap=$(awk -v r="$RPS" 'BEGIN{printf "%.3f", 1/r}'); while :; do ( curl -s -o /dev/null -w '%{http_code}\n' --max-time 10 "$G/api/media/jobs/$K0" >> "$LOAD_LOG" ) & sleep "$gap"; done ) &
LOAD_PID=$!
prev=$(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(json.load(sys.stdin)[-1]["revision"])')
H --set-string podAnnotations.rollout="rb-$(date +%s)" --wait --timeout 300s >/dev/null && ok "upgrade to revision $((prev+1)) (rolling update under load)" || bad "upgrade failed"
sleep 3; t0=$(date +%s)
HELM rollback "$HELM_RELEASE" "$prev" --wait --timeout 300s >/dev/null && ok "helm rollback to revision $prev" || bad "helm rollback failed"
echo "rollback took $(( $(date +%s) - t0 )) s"
sleep 5; kill "$LOAD_PID" 2>/dev/null; wait "$LOAD_PID" 2>/dev/null; LOAD_PID=""; sleep 11
read -r total bad_n < <(awk '{t++} $1 !~ /^2/ {b++} END{printf "%d %d\n", t, b+0}' "$LOAD_LOG")
echo "requests: $total, non-2xx: $bad_n; $(sort "$LOAD_LOG" | uniq -c | tr '\n' ' ')"
(( total > 0 && bad_n == 0 )) && ok "no non-2xx and no dropped request during rolling update and rollback ($total requests at $RPS rps)" || bad "$bad_n of $total requests failed"
rm -f "$LOAD_LOG"; LOAD_LOG=""
[[ "$(served "/api/media/jobs/$z64")" == media-batch ]] && ok "media-batch serving after rollback" || bad "media-batch not serving after rollback"
KI rollout status deploy/media-batch-api --timeout=120s >/dev/null && ok "media-batch-api rollout complete" || bad "media-batch-api not ready"
n=$(KI get scaledjob -o name | grep -c media-batch); [[ "$n" == 2 ]] && ok "both ScaledJobs present after the rollback" || bad "ScaledJobs: $n"
img2=$(KI get deploy media-batch-api -o jsonpath='{.spec.template.spec.containers[0].image}'); [[ "$img2" == "$img" ]] && ok "same image after the rollback ($tag)" || bad "image changed: $img2"
finish
