#!/usr/bin/env bash
# C3 (G7, simulated): rollout of 1,000 sources on kwok fake nodes at maxUnavailable 5 %, then rollback. Needs A1 + A4 and the C2 pilot (fake node c14-kwok-0) done.
# The bench operator works in si-c14-cp (stages C2-C4); kvsim (1 pod per 1,000 sources) makes make-before-break real: the new pod is `Running` on a fake node, kvsim answers set_active for it
# and publishes its telemetry, the old pod stops. The in-cluster driver stage C3 does everything: it creates ProbeRollout `default` (bench label, si-c14-cp) at the probe image, builds 1,000
# CRs at 10/s, settles 5 min, patches spec.image to the rollout image, waits for status Complete (updated == total), holds 1 min, rolls back and waits again. The collector records the
# per-source telemetry gaps (closed gaps between two messages) and the operator's si_rollout_in_flight_peak / si_rollout_sources (source-controller 1.1.0).
#   C14_C3_ROLLOUT_IMAGE   optional: the image to roll out to (default <probe image>-c3; a fake node never pulls it)
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A4
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
[ "$(K get node c14-kwok-0 -o name 2>/dev/null)" ] || { echo "no fake node: run 40-c2-pilot.sh first" >&2; exit 2; }
prep_cp 2 1 || { bad "prepare the control-plane namespace (fake nodes, operator in $NSC, kvsim)"; finish; exit 1; }
if [ -n "${C14_C3_ROLLOUT_IMAGE:-}" ]; then
  helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set-string "driver.plan.rollout_image=$C14_C3_ROLLOUT_IMAGE" >/dev/null || { bad "helm"; finish; exit 1; }
fi
wait_for 120 "operator ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get deploy c14-operator -o json | jq -e '.status.readyReplicas==1' >/dev/null"
run_stage C3 || { bad "driver start"; finish; exit 1; }
wait_stage C3 7200 || echo "(driver for C3 not finished within the wait: the guard and the reaper keep watching)"
JOB="$(KB get job c14-driver-c3 -o json 2>/dev/null)"
[ "$(jq '.status.succeeded//0' <<<"$JOB")" = 1 ] && ok "driver stage C3 passed" || bad "driver stage C3 did not pass (kubectl -n $NSB logs job/c14-driver-c3)"
fetch_results
python3 "$CDIR/figures.py" G7 "$LOCAL/c14.jsonl" > "$LOCAL/g7-c3.json" 2>/dev/null && gate G7 "$LOCAL/g7-c3.json" || bad "no G7 figures (no collector results)"
finish
