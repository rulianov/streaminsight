#!/usr/bin/env bash
# Stage P (per-pod overhead, G2): sleep pods 0, 25, 50, 100, min(150, H), H. A5 only for the last step up to 235 pods.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "stage P creates up to H sleep pods in si-c14-bench"
[ "${C14_EVALUATE_ONLY:-}" = yes ] || [ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
if [ "${C14_EVALUATE_ONLY:-}" != yes ]; then
  run_stage P || { bad "driver start"; finish; exit 1; }
  wait_stage P 7200 || echo "(driver still running or failed; see the Job logs)"
fi
fetch_results || bad "could not fetch results"
python3 "$CDIR/figures.py" G2 "$LOCAL/c14.jsonl" > "$LOCAL/g2.json" && gate G2 "$LOCAL/g2.json"
finish
