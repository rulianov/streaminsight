#!/usr/bin/env bash
# Stage R (G7, real pods): rollout of min(100, H) real bench probes at 20 Mb/s (loopback input) at maxUnavailable 5 %, new image tag (a re-tag of the same digest), then rollback.
# Everything is done by the in-cluster driver stage R: it creates the bench ProbeRollout `default` in si-c14-bench at the probe image (the real one in streaminsight-ingest is never touched:
# BenchGuardKube refuses any other namespace), builds the population, settles 5 min, patches spec.image, waits for Complete, rolls back, waits again. The collector records the per-source
# telemetry gaps; the operator's si_rollout_in_flight_peak gives the mid-replacement percentage (not a pod poll); the driver keeps each probe pod's highest restartCount (event `restarts`).
#   C14_ROLLOUT_IMAGE   full image reference of the re-tag, e.g. <ecr>/streaminsight/probe-worker:<tag>-r2-bench (pushed by the tester; same digest as the base)
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "stage R creates ProbeRollout default in si-c14-bench and up to 100 probe pods (never the real one in streaminsight-ingest)"
: "${C14_ROLLOUT_IMAGE:?set the re-tagged probe image for the rollout}"
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
prep_bench || { bad "operator back on $NSB"; finish; exit 1; }
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set-string "driver.plan.rollout_image=$C14_ROLLOUT_IMAGE" >/dev/null || { bad "helm"; finish; exit 1; }
wait_for 120 "operator ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get deploy c14-operator -o json | jq -e '.status.readyReplicas==1' >/dev/null"
echo "rollout (base image) -> $C14_ROLLOUT_IMAGE and back, driven in-cluster (stage R)"
run_stage R || { bad "driver start"; finish; exit 1; }
wait_stage R 7200 || echo "(driver for R not finished within the wait: the guard and the reaper keep watching)"
JOB="$(KB get job c14-driver-r -o json 2>/dev/null)"
[ "$(jq '.status.succeeded//0' <<<"$JOB")" = 1 ] && ok "driver stage R passed" || bad "driver stage R did not pass (kubectl -n $NSB logs job/c14-driver-r)"
fetch_results
python3 "$CDIR/figures.py" G7 "$LOCAL/c14.jsonl" > "$LOCAL/g7r.json" 2>/dev/null && gate G7 "$LOCAL/g7r.json" || bad "no G7 figures (no collector results)"
finish
