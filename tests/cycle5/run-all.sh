#!/usr/bin/env bash
# Run all cycle 5 acceptance checks (tester, cluster). KUBECONFIG must be set (path only; never printed).
# Needs: kubectl, helm, jq, python3, curl, perl, ssh to the node with passwordless sudo (kernel log, `crictl stop` for the SIGKILL), the staging cluster with
# legacy-core, media-catalog (Step A done: si-media), ts-analysis, and the live staging input `hallmark` (recordings/captures).
# 06 starts a 90 s... recording and analyses, 08 is the 10 GiB gate (about 20 min; SIZE_GIB, KILL1_GIB, KILL2_GIB), 09 and 12 mutate the Helm release (restored by traps),
# 11 loads the API (bounded) and waits for the HPA scale-down (SKIP_HPA_DOWN=1 skips the wait).
# Optional env: FROM=NN (resume), ONLY="03 06", SKIP_BASELINE=1, KEEP_MEDIA=1, SIZE_GIB, LOAD_S, THREADS, WAIT_DOWN_S.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh 1[0-9]-*.sh; do
  [[ -n "${ONLY:-}" && " $ONLY " != *" ${t%%-*} "* ]] && continue
  [[ -n "${FROM:-}" && "${t%%-*}" < "$FROM" ]] && continue
  echo "=== $t"; bash "$t" 2>&1 | grep --line-buffered -v 'Terminated:\|CFPropertyList\|Defaulted container'; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
done
echo "=== 99-cleanup.sh"; bash 99-cleanup.sh 2>&1 | grep --line-buffered -v 'CFPropertyList\|Defaulted container'; [[ ${PIPESTATUS[0]} -eq 0 ]] || rc=1
exit $rc
