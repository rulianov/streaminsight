#!/usr/bin/env bash
# Runs the cycle 13 cluster gates in order (one cycle at a time on the single node, plan: deploy and cluster tests are serial). Long gates sleep for the ring-fill guard (10 min) and
# the shrink windows; the whole run takes several hours. Set SKIP="g6 g12" to leave gates out. G5, G6 (a), G7, G12 and G14 need the operator overrides named in their headers.
cd "$(dirname "$0")"
SKIP="${SKIP:-}"
run() { local n="$1" f="$2"; [[ " $SKIP " == *" $n "* ]] && { echo "== skip $n"; return; }; echo "== $n: $f"; bash "$f"; local rc=$?; echo "== $n exit $rc"; RC=$((RC+rc)); }
RC=0
run t0 00-t0-preconditions.sh
[[ "${HANDOVER:-}" == yes ]] && CONFIRM_HANDOVER=yes run handover 01-handover-fixture.sh
run g1 02-g1-one-pod-per-cr.sh;  run g2 03-g2-edits.sh;  run g3 04-g3-default-sizing.sh;  run g4 05-g4-grow.sh
VARIANT=safety run g4s 05-g4-grow.sh
run g5 06-g5-shrink.sh;  run g6 07-g6-node-full.sh;  run g7 08-g7-oom.sh;  run g8 09-g8-crash-idempotence.sh;  run g9 10-g9-leader-failover.sh
run g10 11-g10-engine-flip.sh;  run g11 12-g11-record-flip.sh;  run g12 13-g12-rollout-rollback.sh;  run g13 14-g13-placement.sh
run g14 15-g14-rates-and-writes.sh;  run g15 16-g15-model-check.sh
bash 99-cleanup.sh
echo "== all gates done, failing scripts: $RC"; exit $((RC > 0))
