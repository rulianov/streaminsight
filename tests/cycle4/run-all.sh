#!/usr/bin/env bash
# Run all cycle 4 acceptance checks (tester, cluster). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, curl, local ffmpeg/ffprobe, ssh to the node with passwordless sudo (kernel log); the staging
# cluster with legacy-core and media-inspector deployed and a live staging input (real capture). 07/09 kill worker pods, 09 deletes
# API pods, 08/12 mutate the Helm release (restored by traps). Optional env: FROM=NN (resume), ONLY="06 08", SKIP_REAL=1, SKIP_CRASH_LOOP=1, SKIP_HPA_DOWN=1, KEEP_MEDIA=1.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh 1[0-9]-*.sh; do
  [[ -n "${ONLY:-}" && " $ONLY " != *" ${t%%-*} "* ]] && continue    # ONLY="06 08" runs just those
  [[ -n "${FROM:-}" && "${t%%-*}" < "$FROM" ]] && continue      # FROM=05 resumes at 05
  echo "=== $t"; bash "$t" 2>&1 | grep --line-buffered -v 'Terminated:' ; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh || rc=1
exit $rc
