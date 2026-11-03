#!/usr/bin/env bash
# Run all cycle 6 acceptance checks (tester, cluster). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, curl, ssh to the node with passwordless sudo (kernel log), the staging cluster with legacy-core, ts-analysis, KEDA, NATS
# (stream EVENTS) and PostgreSQL deployed, and live staging inputs hallmark (SCTE-35) and SPORTS1-VVC (real captures; R1 waits for an armed trigger, up to R1_WAIT s).
# 09/10/11 kill worker pods and use scratch pods (the shared PostgreSQL/NATS/legacy-core are never taken down; scope=all only against a stub legacy);
# 09 (f) restarts the API; 12 loads the API (bounded) and waits for the HPA scale-down; 14 mutates the Helm release (restored by traps).
# Optional env: FROM=NN (resume), ONLY="03 06", SKIP_R3=1, SKIP_CRASH_LOOP=1, SKIP_HPA_DOWN=1, KEEP_MEDIA=1, PURGE_EVENTS=1 (purge EVENTS in 99), R1_WAIT.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh 1[0-9]-*.sh; do
  [[ -n "${ONLY:-}" && " $ONLY " != *" ${t%%-*} "* ]] && continue
  [[ -n "${FROM:-}" && "${t%%-*}" < "$FROM" ]] && continue
  echo "=== $t"; bash "$t" 2>&1 | grep --line-buffered -v 'Terminated:\|CFPropertyList' ; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh 2>&1 | grep --line-buffered -v 'CFPropertyList'; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
exit $rc
