#!/usr/bin/env bash
# Stage R (G7, real pods): rollout of the top D20 population (or 100 pods) at maxUnavailable 5 %, new image tag (a re-tag of the same digest), then rollback.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "stage R patches ProbeRollout default of si-c14-bench (never the real one in streaminsight-ingest)"
: "${C14_ROLLOUT_IMAGE:?set the re-tagged probe image for the rollout}"
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
CUR="$(KB get proberollout default -o jsonpath='{.spec.image}' 2>/dev/null)"
[ -n "$CUR" ] || { echo "no ProbeRollout default in $NSB: create it from the probe image first" >&2; exit 2; }
echo "rollout $CUR -> $C14_ROLLOUT_IMAGE; the in-cluster sampler (operator /metrics, not a 5 s pod poll) records the mid-replacement percentage"
KB patch proberollout default --type merge -p "{\"spec\":{\"image\":\"$C14_ROLLOUT_IMAGE\"}}" && ok "rollout started" || bad "patch"
wait_for 1800 "rollout complete" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get proberollout default -o json | jq -e '.status.phase==\"Complete\" or .status.updated==.status.total'"
KB patch proberollout default --type merge -p "{\"spec\":{\"image\":\"$CUR\"}}" && ok "rollback started" || bad "rollback patch"
wait_for 1800 "rollback complete" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get proberollout default -o json | jq -e '.status.phase==\"Complete\" or .status.updated==.status.total'"
fetch_results
python3 "$CDIR/figures.py" G7 "$LOCAL/c14.jsonl" > "$LOCAL/g7r.json" 2>/dev/null && gate G7 "$LOCAL/g7r.json"
finish
