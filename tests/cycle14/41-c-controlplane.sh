#!/usr/bin/env bash
# C1 (A1) and C2-C4 (A1 + A4): 2,000 CRs; 2,000 Running pods on kwok fake nodes at 10 pods/s; rollout of 1,000 at 5 %; health-service D2 at 2,000 and 5,000 pods. G6, G7 (C3), G9.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "C1/C2-C4 create up to 2,000 LiveSources and 5,000 bare kwok pods"
STAGES="${C14_STAGES:-C1}"
case " $STAGES " in *" C2 "*|*" C3 "*|*" C4 "*) approve A4 "kwok fake nodes (cluster-scoped, visible to node watchers; Q6: shadow NODE_STALE events accepted for about 3 h)";; esac
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
for st in $STAGES; do
  echo "== stage $st"
  case "$st" in C3|C4) bad "stage $st is NOT BUILT in si-loadgen 0.1.0 (C3 rollout on fake nodes needs a ProbeRollout in si-c14-cp; C4 needs the scratch c14-hs and 3,000 bare kwok pods): see docs/cycle14-implementation.md, open items"; continue;; esac
  if [ "$st" != C1 ]; then
    [ "$(K get node c14-kwok-0 -o name 2>/dev/null)" ] || { bad "no fake node: run 40-c2-pilot.sh first"; break; }
  fi
  run_stage "$st" || { bad "$st driver start"; break; }
  wait_stage "$st" 10800 || echo "(driver for $st not finished within the wait)"
done
fetch_results
for g in G6 G7 G9; do python3 "$CDIR/figures.py" "$g" "$LOCAL/c14.jsonl" > "$LOCAL/${g,,}.json" 2>/dev/null && gate "$g" "$LOCAL/${g,,}.json"; done
finish
