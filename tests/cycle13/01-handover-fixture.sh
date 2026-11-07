#!/usr/bin/env bash
# Handover of the 13 shadow pods from the cycle 12 fixture to the operator: ONE source at a time, delete the fixture pod, wait until the operator's pod for the same CR is Running
# and reports `running` in the KV. One reconnect per source (shadow only, user decision 14.1 #4: shadow pods on all 13 inputs stay). Needs CONFIRM_HANDOVER=yes.
source "$(dirname "$0")/common.sh"
[[ "${CONFIRM_HANDOVER:-}" == yes ]] || { echo "set CONFIRM_HANDOVER=yes to replace the cycle 12 fixture pods (one reconnect per source, shadow only)"; exit 2; }
tools_up || { bad tools; finish; exit 1; }
for pod in $(KI get pods -l streaminsight.io/fixture=cycle12 -o name | sed 's#pod/##' | sort); do
  cr=$(KI get pod "$pod" -o jsonpath='{.metadata.labels.streaminsight\.io/source-key}' >/dev/null; KI get pod "$pod" -o jsonpath='{.metadata.annotations.streaminsight\.io/source-name}')
  [[ "$cr" == c12-* || "$cr" == *synth* ]] && { echo "  skip scratch fixture $pod"; continue; }
  echo "  handover $cr"
  KI delete pod "$pod" --wait=true --timeout=120s >/dev/null || { bad "delete $pod"; continue; }
  wait_for 180 "operator pod for $cr" bash -c "kubectl -n $ING_NS get pods -l streaminsight.io/cr=$cr,app.kubernetes.io/managed-by=source-controller -o json | jq -e '.items[0].status.phase==\"Running\"'" \
    && ok "operator pod Running for $cr" || bad "no operator pod for $cr: $(KI get livesource "$cr" -o jsonpath='{.status.reason}')"
  wait_for 90 "KV running for $cr" bash -c "kubectl -n $ING_NS exec si13-drv -- env NATS_URL=nats://nats.$DATA_NS.svc:4222 python -I /work/d_kv.py SOURCE_STATE_SHADOW $cr | grep -q ' running '" \
    && ok "KV running for $cr" || bad "KV not running for $cr"
done
finish
