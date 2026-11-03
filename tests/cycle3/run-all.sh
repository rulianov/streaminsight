#!/usr/bin/env bash
# Run all cycle 3 acceptance checks (tester, cluster). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, curl, ssh to the node with passwordless sudo (kernel log); staging cluster with legacy-core,
# pq-service and media-batch deployed and at least one live staging input (real captures). 08 and 11 kill worker pods, restart
# media-batch-api and mutate the Helm release (restored). Optional: SKIP_CRASH_LOOP=1, SKIP_REAL=1 (skip 05 and use synthetic only
# where possible), KEEP_MEDIA=1, REAL_JOB_TIMEOUT.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh 1[0-9]-*.sh; do
  [[ "${SKIP_REAL:-0}" == 1 && "$t" == 05-* ]] && continue
  echo "=== $t"; bash "$t" 2>&1 | grep -v 'Terminated:' ; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh || rc=1
exit $rc
