#!/usr/bin/env bash
# Run the cycle 11 cluster checks (tester). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, curl, ssh to the node (kernel log), source-registry + probe-gateway deployed (routes OFF) and staging legacy-core running.
# Order: 01 (T0 + BEFORE snapshot) ... 13 (enables both routes briefly, always disabled again) ... 14 (HPA load, ~15 min) ... 99 (cleanup + proof that the 13 originals are unchanged).
# Local (no cluster) checks of the same cycle: run-local.sh.
# Forbidden here (never run): restarting legacy-core, changing/deleting any of the 13 original inputs, cluster-scoped changes, any write to 192.0.2.159 (only 09 reads its export, GET).
# Optional env: ONLY="03 06", FROM=NN, NEW_TAG (12), LAT_S / LAT_RPS (05), LOAD_S / DOWN_S (14), N (10; default 1000 sources)
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh 1[0-9]-*.sh; do
  [[ -n "${ONLY:-}" && " $ONLY " != *" ${t%%-*} "* ]] && continue
  [[ -n "${FROM:-}" && "${t%%-*}" < "$FROM" ]] && continue
  echo "=== $t"; bash "$t" 2>&1 | grep --line-buffered -v 'Terminated:\|would violate PodSecurity'; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh 2>&1; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
exit $rc
