#!/usr/bin/env bash
# A rolling update with 2 replicas gives no 5xx (and no connection failures) at RPS (default 10) requests/second.
# MODE=restart (default): kubectl rollout restart.   MODE=helm: helm upgrade --reuse-values with a forced new ReplicaSet.
source "$(dirname "$0")/common.sh"
MODE="${MODE:-restart}"
reps=$(K -n "$STG_NS" get deploy web-ui -o jsonpath='{.spec.replicas}')
[[ "$reps" == "2" ]] && ok "replicas = 2" || bad "replicas = $reps (expected 2)"
strat=$(K -n "$STG_NS" get deploy web-ui -o jsonpath='{.spec.strategy.rollingUpdate.maxUnavailable}/{.spec.strategy.rollingUpdate.maxSurge}')
[[ "$strat" == "0/1" ]] && ok "maxUnavailable 0 / maxSurge 1" || bad "strategy is $strat"
[[ "$(code_of "$GATEWAY_URL/")" == "200" ]] && ok "baseline GET / is 200" || bad "baseline GET / failed"
echo "load: $RPS rps against $GATEWAY_URL during a $MODE rollout"
load_start; sleep 5
if [[ "$MODE" == "helm" ]]; then
  repo=$(deployed_repo); tag="${WEBUI_IMAGE_TAG:-$(deployed_tag)}"
  HELM upgrade web-ui "$ROOT/deploy/web-ui" --reuse-values --set image.repository="$repo" --set image.tag="$tag" \
    --set-string podAnnotations.rollout="$(date +%s)" --wait --timeout "$ROLLOUT_TIMEOUT" >/dev/null
  rc=$?
else
  K -n "$STG_NS" rollout restart deploy/web-ui >/dev/null
  K -n "$STG_NS" rollout status deploy/web-ui --timeout="$ROLLOUT_TIMEOUT" >/dev/null; rc=$?
fi
[[ $rc -eq 0 ]] && ok "rollout completed" || bad "rollout failed (rc=$rc)"
sleep 5; load_stop
read -r total bad_n < <(load_summary)
echo "requests: $total, non-2xx/3xx (incl. 000): $bad_n; distribution: $(sort "$LOAD_LOG" | uniq -c | tr '\n' ' ')"
(( total >= RPS * 10 )) && ok "enough requests were sent ($total)" || bad "only $total requests were sent"
(( bad_n == 0 )) && ok "no 5xx or failed requests during the rollout" || bad "$bad_n failed requests during the rollout"
check "2 ready replicas after rollout" bash -c "[[ \$(kubectl --kubeconfig=\"$KUBECONFIG\" -n $STG_NS get deploy web-ui -o jsonpath='{.status.readyReplicas}') == 2 ]]"
finish
