#!/usr/bin/env bash
# `helm rollback` completes in under 60 s and traffic is not interrupted.
# Creates a new revision (forced rollout), then rolls back to the previous one under RPS load.
source "$(dirname "$0")/common.sh"
repo=$(deployed_repo); tag="${WEBUI_IMAGE_TAG:-$(deployed_tag)}"
prev=$(HELM history web-ui -o json | python3 -c 'import sys,json; print(json.load(sys.stdin)[-1]["revision"])')
[[ -n "$prev" ]] && ok "current revision: $prev" || { bad "cannot read helm history"; finish; exit 1; }
HELM upgrade web-ui "$ROOT/deploy/web-ui" --reuse-values --set image.repository="$repo" --set image.tag="$tag" \
  --set-string podAnnotations.rollout="rb-$(date +%s)" --wait --timeout "$ROLLOUT_TIMEOUT" >/dev/null \
  && ok "upgrade to revision $((prev+1))" || bad "upgrade failed"
load_start; sleep 5
t0=$(date +%s)
HELM rollback web-ui "$prev" --wait --timeout 60s >/dev/null; rc=$?
dt=$(( $(date +%s) - t0 ))
[[ $rc -eq 0 ]] && ok "helm rollback to $prev succeeded" || bad "helm rollback failed (rc=$rc)"
(( dt < 60 )) && ok "helm rollback took ${dt}s (< 60 s)" || bad "helm rollback took ${dt}s"
sleep 5; load_stop
read -r total bad_n < <(load_summary)
echo "requests: $total, non-2xx/3xx: $bad_n; distribution: $(sort "$LOAD_LOG" | uniq -c | tr '\n' ' ')"
(( bad_n == 0 )) && ok "no interruption during rollback" || bad "$bad_n failed requests during rollback"
[[ "$(code_of "$GATEWAY_URL/")" == "200" ]] && ok "GET / is 200 after rollback" || bad "GET / failed after rollback"
# Route rollback path: removing the web-ui route hands the UI back to legacy-core (checked only when DESTRUCTIVE_ROUTE=1).
if [[ "${DESTRUCTIVE_ROUTE:-0}" == "1" ]]; then
  HELM upgrade web-ui "$ROOT/deploy/web-ui" --reuse-values --set route.enabled=false --wait >/dev/null
  sleep 5
  s=$(curl -sI --max-time 15 "$GATEWAY_URL/" | tr -d '\r' | grep -ic '^x-served-by: web-ui')
  [[ "$s" == "0" ]] && ok "route disabled: legacy-core serves / again" || bad "web-ui still serves / with the route disabled"
  [[ "$(code_of "$GATEWAY_URL/")" == "200" ]] && ok "GET / is 200 via legacy-core" || bad "GET / failed via legacy-core"
  HELM upgrade web-ui "$ROOT/deploy/web-ui" --reuse-values --set route.enabled=true --wait >/dev/null && sleep 5
fi
finish
