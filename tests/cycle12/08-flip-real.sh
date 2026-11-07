#!/usr/bin/env bash
# First attempt (2026-11-05) was denied by the permission system. Run on 2026-11-06/07 after explicit user approval: usage `08-flip-real.sh [la|SPORTS1-VVC]` (one source per run, default both one after the other).
# An EXIT trap sets the engine annotation of the flipped CR back to legacy if the script is interrupted.
# Gate C on two REAL inputs, flipped to engine=probe for a few minutes each (design 8.4): `la` (multicast, 10 Mb/s) and `SPORTS1-VVC` (SRT, 6 Mb/s). Read-only verbs plus one buffer capture
# (analyze=false, own file deleted again). Preconditions (staging /api/status, read-only): no recording and no trigger on legacy for that source. The flip back is the last step of each
# test and is timed: legacy-core must answer again within 2 s. ONLY outside the shadow window. The only CR change is the engine annotation.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
FLIPPED=""; trap '[[ -n "$FLIPPED" ]] && KI annotate livesource "$FLIPPED" streaminsight.io/engine=legacy --overwrite >/dev/null 2>&1' EXIT
for pair in "la ls-la-b737ca7ee5" "SPORTS1-VVC ls-sports1-vvc-7d392d80c1"; do
  set -- $pair; SID=$1; CR=$2; [[ $# -ge 0 && -n "${ONLY:-}" && "$ONLY" != "$SID" ]] && continue; echo "[$(date -u +%T)] flip test $SID"
  pre=$(legacy_status | jq -r --arg id "$SID" '.streams[]|select(.id==$id)|"\(.recording==null) \(.trigger==null)"')
  [[ "$pre" == "true true" ]] && ok "$SID: no recording and no trigger on legacy" || { bad "$SID: precondition failed ($pre)"; continue; }
  up0=$(drv d_flip.py upstream "$SID" | grep -o "upstream=[a-z-]*" | head -1); echo "  before the flip: $up0"; [[ "$up0" == "upstream=legacy-core" ]] && ok "$SID: served by legacy-core before the flip" || bad "$SID: before flip $up0"
  FLIPPED="$CR"; echo "[$(date -u +%T)] FLIP $CR -> probe"
  KI annotate livesource "$CR" streaminsight.io/engine=probe --overwrite >/dev/null
  t0=$(python3 -c "import time;print(time.time())")
  for i in $(seq 1 40); do u=$(drv d_flip.py upstream "$SID" | grep -o "upstream=[a-z-]*"); [[ "$u" == "upstream=probe" ]] && break; sleep 0.25; done
  echo "  flip to probe took ~$(python3 -c "import time;print(round(time.time()-$t0,1))") s (polling cost included): $u"
  [[ "$u" == "upstream=probe" ]] && ok "$SID: gateway routes to the probe after the annotation" || bad "$SID: gateway still on '$u'"
  drv_checks d_cmds.py readonly "$SID"
  drv_checks d_cmds.py realcap "$SID"
  KI annotate livesource "$CR" streaminsight.io/engine=legacy --overwrite >/dev/null; FLIPPED=""; echo "[$(date -u +%T)] REVERT $CR -> legacy"
  t1=$(python3 -c "import time;print(time.time())")
  drv_checks d_flip.py back "$SID" "$t1"
  eng=$(KI get livesource "$CR" -o jsonpath='{.metadata.annotations.streaminsight\.io/engine}'); [[ "$eng" == legacy ]] && ok "$SID: CR engine annotation back to legacy" || bad "$SID: engine annotation is '$eng'"
done
finish
