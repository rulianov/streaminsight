#!/usr/bin/env bash
# NOT PART OF run-all. The switch to metrics-service (design 5 and 9 step 6; user questions Q2 timing and Q3 probe-gateway route). Needs the user's explicit approval:
#   I_HAVE_USER_APPROVAL=q2q3 tests/cycle9/route-enable.sh            (enable)   |   ROLLBACK=1 tests/cycle9/route-enable.sh   (disable; always allowed)
# Enable = metrics route on + probe-gateway historyUrl -> metrics-service. Rollback = historyUrl "" and route off (legacy-core never stopped storing).
source "$(dirname "$0")/common.sh"
if [[ "${ROLLBACK:-0}" == 1 ]]; then
  HELM -n $STG_NS upgrade probe-gateway "$ROOT/deploy/probe-gateway" --reset-then-reuse-values --set config.historyUrl="" --wait >/dev/null && ok "probe-gateway historyUrl cleared"
  HELM -n $STG_NS upgrade $MS_REL "$ROOT/deploy/metrics-service" --reset-then-reuse-values --set route.enabled=false --wait >/dev/null && ok "metrics route off"
  finish; exit
fi
need_approval q2q3 "enabling the metrics route and probe-gateway historyUrl (the UI would read metrics-service)"
tools_up || { bad tools; finish; exit 1; }
wait_lag 60 || { bad "pipeline not caught up; refusing"; finish; exit 1; }
HELM -n $STG_NS upgrade probe-gateway "$ROOT/deploy/probe-gateway" --reset-then-reuse-values --set config.historyUrl=http://metrics-service-api.streaminsight-staging.svc --wait >/dev/null && ok "probe-gateway historyUrl set" || bad "historyUrl"
HELM -n $STG_NS upgrade $MS_REL "$ROOT/deploy/metrics-service" --reset-then-reuse-values --set route.enabled=true --wait >/dev/null && ok "metrics route on" || bad "route"
drv_checks d_parity.py real --ref L --windows 15m,1h --random 3
finish
