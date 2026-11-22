#!/usr/bin/env bash
# Runs the cycle 22 W4/W5 cluster gates in order (one cycle at a time on the single node). WRITTEN, NOT RUN by the coder.
# Gated by hand: G3 (mail: SCHED_APPROVED=yes MAIL_DEST=<test destination>), G4 (LOADGEN_READY=yes), G5 (ROLLBACK_APPROVED=yes). SKIP="g4" leaves gates out.
cd "$(dirname "$0")"
SKIP="${SKIP:-}"; RC=0
run() { local n="$1" f="$2"; [[ " $SKIP " == *" $n "* ]] && { echo "== skip $n"; return; }; echo "== $n: $f"; bash "$f"; local rc=$?; echo "== $n exit $rc"; RC=$((RC+rc)); }
run g0 cluster-00-preconditions.sh
run g1 cluster-01-aggregates.sh
run g2 cluster-02-parity.sh
run g3 cluster-03-scheduler.sh
run g4 cluster-04-scale.sh
run g5 cluster-05-rollback.sh
run cleanup cluster-99-cleanup.sh
echo "== all gates done, failing scripts: $RC"; exit $((RC > 0))
