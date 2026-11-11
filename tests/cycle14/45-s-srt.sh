#!/usr/bin/env bash
# Stage S (G5): SRT callers at 20 Mb/s, 10 / 50 / 100 sources from at most 4 generator pods of 25 listeners.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "stage S runs up to 4 SRT generator pods and 100 probe pods"
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set srtGenerators.count=4 --set operator.targetNamespace="$NSB" >/dev/null
wait_for 180 "generators ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get deploy -l streaminsight.io/bench-role=workload -o json | jq -e '[.items[].status.readyReplicas//0]|min>=1'"
run_stage S || { bad "driver start"; finish; exit 1; }
wait_stage S 7200 || echo "(driver not finished)"
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set srtGenerators.count=0 >/dev/null
fetch_results
python3 "$CDIR/figures.py" G5 "$LOCAL/c14.jsonl" > "$LOCAL/g5.json" 2>/dev/null && gate G5 "$LOCAL/g5.json"
finish
