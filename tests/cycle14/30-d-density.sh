#!/usr/bin/env bash
# Stages D5, D20, D50 (density on the gated loopback input, G3). The unattended overnight block (about 11 h). A5 (235 pods) only for ONE 2 h window with C14_APPROVED_A5=yes.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "density stages create up to H probe pods (LiveSources file://) in si-c14-bench"
[ "${C14_EVALUATE_ONLY:-}" = yes ] || [ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
for st in ${C14_STAGES:-D5 D20 D50}; do
  echo "== stage $st"
  [ "${C14_EVALUATE_ONLY:-}" = yes ] || [ "$(guard_state)" = run ] || { bad "guard state '$(guard_state)' before $st: stopping the block"; break; }
  if [ "${C14_EVALUATE_ONLY:-}" != yes ]; then
    run_stage "$st" || { bad "$st driver start"; break; }
    wait_stage "$st" 14400 || echo "(driver for $st not finished within the wait; see the Job logs)"
  fi
  fetch_results
  python3 "$CDIR/figures.py" G3 "$LOCAL/c14.jsonl" --stage "$st" > "$LOCAL/g3-$st.json" && gate G3 "$LOCAL/g3-$st.json"
done
finish
