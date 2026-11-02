#!/usr/bin/env bash
# Run all cycle 2 acceptance checks (tester, cluster). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, curl; staging cluster with legacy-core and pq-service deployed.
# Optional: CLIP_SECONDS=30 (longer comparisons for cancel/restart tests), REAL_REF/REAL_OUT (real capture pair),
# SKIP_CRASH_LOOP=1, CHROME_CHECK=1, KEEP_MEDIA=1. 06, 07 and 09 kill worker pods / restart or roll back pq-service.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh; do echo "=== $t"; bash "$t" || rc=1; done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh || rc=1
exit $rc
