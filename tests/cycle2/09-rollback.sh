#!/usr/bin/env bash
# (1) Route rollback: disabling the route returns /api/pq to legacy-core; (2) helm rollback keeps pq-api available
# (no 5xx at RPS requests/s on /api/pq/jobs). Mutates the release (restored at the end). Needs helm + image values.
source "$(dirname "$0")/common.sh"
RPS="${RPS:-5}"
served() { curl -sI --max-time 15 "$GATEWAY_URL$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
img=$(KI get deploy pq-api -o jsonpath='{.spec.template.spec.containers[0].image}'); repo="${PQ_IMAGE_REPO:-${img%:*}}"; tag="${PQ_IMAGE_TAG:-${img##*:}}"
H() { HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/pq-service" --reset-then-reuse-values --set image.repository="$repo" --set image.tag="$tag" "$@"; }
# Safety net: whatever happens (failure, Ctrl-C, kill), leave the route enabled.
ROUTE_OFF=0
restore_route() {
  if [[ "$ROUTE_OFF" == "1" ]]; then echo "restoring route.enabled=true"; H --set route.enabled=true --wait --timeout 120s >/dev/null 2>&1 && ROUTE_OFF=0; fi
  cleanup
}
trap restore_route EXIT; trap 'exit 130' INT TERM
# (1) route
[[ "$(served /api/pq/files)" == "pq-service" ]] && ok "route on: pq-service serves /api/pq/files" || bad "route not serving before the test"
ROUTE_OFF=1; H --set route.enabled=false --wait --timeout 120s >/dev/null && ok "helm upgrade route.enabled=false" || bad "upgrade failed"
sleep 6
[[ -z "$(served /api/pq/files)" ]] && ok "route off: legacy-core serves /api/pq/files (no X-Served-By)" || bad "pq-service still serves"
[[ "$(code "$GATEWAY_URL/api/pq/files")" == "200" ]] && ok "UI tab API works against legacy" || bad "GET /api/pq/files failed via legacy"
H --set route.enabled=true --wait --timeout 120s >/dev/null && ROUTE_OFF=0; sleep 6
[[ "$(served /api/pq/files)" == "pq-service" ]] && ok "route back on" || bad "route did not come back"
# (2) helm rollback under load
LOAD_LOG=$(mktemp)
( gap=$(awk -v r="$RPS" 'BEGIN{printf "%.3f", 1/r}'); while :; do ( curl -s -o /dev/null -w '%{http_code}\n' --max-time 10 "$GATEWAY_URL/api/pq/jobs" >> "$LOAD_LOG" ) & sleep "$gap"; done ) &
LOAD_PID=$!
prev=$(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(json.load(sys.stdin)[-1]["revision"])')
H --set-string podAnnotations.rollout="rb-$(date +%s)" --wait --timeout 180s >/dev/null && ok "upgrade to revision $((prev+1)) (rolling update under load)" || bad "upgrade failed"
sleep 3; t0=$(date +%s)
HELM rollback "$HELM_RELEASE" "$prev" --wait --timeout 120s >/dev/null && ok "helm rollback to $prev" || bad "helm rollback failed"
echo "rollback took $(( $(date +%s) - t0 )) s"
sleep 5; kill "$LOAD_PID" 2>/dev/null; wait "$LOAD_PID" 2>/dev/null; LOAD_PID=""; sleep 11
read -r total bad_n < <(awk '{t++} $1 !~ /^[23]/ {b++} END{printf "%d %d\n", t, b}' "$LOAD_LOG")
echo "requests: $total, non-2xx/3xx: $bad_n; $(sort "$LOAD_LOG" | uniq -c | tr '\n' ' ')"
(( total > 0 && bad_n == 0 )) && ok "no 5xx / failed request during rollout and rollback" || bad "$bad_n of $total requests failed"
rm -f "$LOAD_LOG"; LOAD_LOG=""
[[ "$(served /api/pq/files)" == "pq-service" ]] && ok "pq-service serving after rollback" || bad "pq-service not serving after rollback"
KI rollout status deploy/pq-api --timeout=120s >/dev/null && ok "pq-api rollout complete" || bad "pq-api not ready"
finish
