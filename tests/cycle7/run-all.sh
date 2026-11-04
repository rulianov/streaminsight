#!/usr/bin/env bash
# Run the cycle 7 cluster checks (tester). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, ssh to the node (kernel log), alarm-service + legacy-bridge deployed (route OFF) and staging legacy-core running.
# Order matters for Gate A: run 15 (soak CronJob) as soon as the bridge runs, 06/07/08/09 inject faults while the window ages, 03/04 (Gate A) need >= 2 h of bridge window (GATE_A_MIN_S).
# 05 / 12 (latency through P and G) must run outside fault windows. 16 (SOAK_FINAL=1) evaluates the 24 h soak (>= 24 h after the bridge window start).
# Forbidden on staging legacy-core (never run here): restart, scope=stream / scope=all deletes, DELETE /api/database, BRIDGE_START=earliest, read-write mount.
# Optional env: FROM=NN, ONLY="03 06", GATE_A_MIN_S, LAT_S, LAT_G_S, SKIP_SCRATCH, HPA_LOAD_S, HPA_DOWN_S, IMPACT_S, DROP_SOAK
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh 1[0-9]-*.sh; do
  [[ -n "${ONLY:-}" && " $ONLY " != *" ${t%%-*} "* ]] && continue
  [[ -n "${FROM:-}" && "${t%%-*}" < "$FROM" ]] && continue
  [[ "${t%%-*}" == 16 && -z "${SOAK_FINAL:-}" ]] && { echo "=== $t skipped (SOAK_FINAL=1 to evaluate the 24 h soak; needs >= 24 h of bridge window)"; continue; }
  echo "=== $t"; bash "$t" 2>&1 | grep --line-buffered -v 'Terminated:\|CFPropertyList\|would violate PodSecurity'; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh 2>&1 | grep --line-buffered -v 'CFPropertyList'; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
exit $rc
