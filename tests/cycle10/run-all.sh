#!/usr/bin/env bash
# Runs the cycle 10 cluster gates in order (one cycle at a time on the single node). WRITTEN, NOT RUN by the coder. Needs NT_IMAGE for scratch.sh. SKIP="g6 g12" leaves gates out.
# G4 (b) (24 h shadow on the real staging feed) and the G5 variant with the real cycle 13 fixture source are run by the tester by hand (archive/cycles-0-25:docs/cycle10-implementation.md).
cd "$(dirname "$0")"
SKIP="${SKIP:-}"; RC=0
run() { local n="$1" f="$2"; [[ " $SKIP " == *" $n "* ]] && { echo "== skip $n"; return; }; echo "== $n: $f"; bash "$f"; local rc=$?; echo "== $n exit $rc"; RC=$((RC+rc)); }
run scratch scratch.sh
run g0 00-preconditions.sh
run g3 01-g3-parity.sh
run g6 02-g6-leader-kill.sh;  MODE=upgrade RUNS=2 run g6u 02-g6-leader-kill.sh;  MODE=rollback RUNS=2 run g6r 02-g6-leader-kill.sh
run g7 03-g7-state-across-kill.sh
run g8 04-g8-delivery-failures.sh
run g4 05-g4-input-down.sh
run g5 06-g5-probe-feed.sh
run g9 07-g9-outages.sh
[[ -n "${SCRATCH_LEGACY_URL:-}" ]] && run g10 08-g10-api-parity.sh
run g11 09-g11-security.sh
run g12 10-g12-resources-latency.sh
run cleanup 99-cleanup.sh
echo "== all gates done, failing scripts: $RC"; exit $((RC > 0))
