#!/usr/bin/env bash
# C1 (A1) and C2-C4 (A1 + A4; C4 also A6): 2,000 CRs; 2,000 Running pods on kwok fake nodes at 10 pods/s; rollout of 1,000 at 5 % (42-c3-rollout.sh); health-service D2 at 2,000 and
# 5,000 pods (43-c4-health-poll.sh). G6, G7 (C3), G9 (C4).   C14_STAGES="C1 C2 C3 C4" (default C1).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "C1/C2-C4 create up to 2,000 LiveSources and 5,000 bare kwok pods"
STAGES="${C14_STAGES:-C1}"
case " $STAGES " in *" C2 "*|*" C3 "*|*" C4 "*) approve A4 "kwok fake nodes (cluster-scoped, visible to node watchers; Q6: shadow NODE_STALE events accepted for about 3 h)";; esac
case " $STAGES " in *" C4 "*) approve A6 "stage C4's scratch health-service uses schema hs14scratch of the shared PostgreSQL";; esac
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
for st in $STAGES; do
  echo "== stage $st"
  case "$st" in
    C3) bash "$CDIR/42-c3-rollout.sh" || bad "stage C3 (42-c3-rollout.sh) reported failures"; continue;;
    C4) bash "$CDIR/43-c4-health-poll.sh" || bad "stage C4 (43-c4-health-poll.sh) reported failures"; continue;;
    C2) [ "$(K get node c14-kwok-0 -o name 2>/dev/null)" ] || { bad "no fake node: run 40-c2-pilot.sh first"; break; }
        prep_cp 2 2 || { bad "prepare $NSC (2 fake nodes, 2 kvsim)"; break; };;
    C1) prep_bench || { bad "prepare $NSB"; break; };;
  esac
  run_stage "$st" || { bad "$st driver start"; break; }
  wait_stage "$st" 10800 || echo "(driver for $st not finished within the wait)"
  [ "$(KB get job "c14-driver-$(echo "$st" | tr 'A-Z' 'a-z')" -o jsonpath='{.status.failed}' 2>/dev/null)" = 1 ] && { bad "stage $st driver Job failed: not starting later stages"; break; }
done
fetch_results
case " $STAGES " in *" C2 "*) python3 "$CDIR/figures.py" G6 "$LOCAL/c14.jsonl" > "$LOCAL/g6.json" 2>/dev/null && gate G6 "$LOCAL/g6.json" || bad "no G6 figures";; esac
finish
