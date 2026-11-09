#!/usr/bin/env bash
# Runs the cycle 15 cluster gates in order (one cycle at a time on the single node). WRITTEN, NOT RUN by the coder. Needs HS_IMAGE for scratch.sh and g16 (and NT_IMAGE for g10/g19).
# SKIP="g4 g6" leaves gates out. By hand / with approval (never run by default): G4 (UDP drops: G4_APPROVED=yes unless the notifier has no enabled channel), G9 (24 h after the shadow
# window), 10b (the real event switch: SWITCH_APPROVED=yes) and G17 (routes: ROUTES_APPROVED=yes + GATEWAY_URL). G6 (1 h) and G18 (1 h) are long: SECONDS_TOTAL shortens them for a dry run.
cd "$(dirname "$0")"
SKIP="${SKIP:-}"; RC=0
run() { local n="$1" f="$2"; [[ " $SKIP " == *" $n "* ]] && { echo "== skip $n"; return; }; echo "== $n: $f"; bash "$f"; local rc=$?; echo "== $n exit $rc"; RC=$((RC+rc)); }
run scratch scratch.sh
run g0 00-preconditions.sh
run g1 01-g1-replay.sh
run g2 02-g2-api-health.sh
run g3 03-g3-values.sh
[[ -n "${RUN_G4:-}" ]] && run g4 04-g4-udp-event.sh
run g5 05-g5-rules.sh
run g6 06-g6-status.sh
run g7 07-g7-interfaces.sh
run g8 08-g8-clean.sh
[[ -n "${NT_IMAGE:-}" ]] && run g10 10-g10-switch.sh
run g11 11-g11-leader.sh
run g12 12-g12-agent-rollout.sh
run g13 13-g13-pg-cap.sh
run g14 14-g14-dependencies.sh
run g15 15-g15-poison.sh
run g16 16-g16-rollout.sh
run g18 18-g18-resources.sh
[[ -n "${NT_IMAGE:-}" ]] && run g19 19-g19-timezone.sh
run cleanup 99-cleanup.sh
echo "== all gates done, failing scripts: $RC"; exit $((RC > 0))
