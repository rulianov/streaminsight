#!/usr/bin/env bash
# The REAL event switch (design 12 step 5): legacy-bridge-events off, health-service events live. NOT part of run-all.sh. Needs the user's go-ahead (Q1/Q14):
#   SWITCH_APPROVED=yes tests/cycle15/10b-switch-real.sh switch      # (a) record, (b) bridge to 0, (c) subject live, (d) verify one test event end to end
#   SWITCH_APPROVED=yes tests/cycle15/10b-switch-real.sh rollback    # (c) subject shadow, drop the bridge cursor key, bridge back to 1, verify NO replay
# The cursor lesson (design 12): a restarted bridge resumes from its KV cursor and would REPLAY the legacy events written while it was off. Purging the key
# `SI_LEGACY_BRIDGE/events` gives it first-start semantics (cursor = the current maximum legacy row, no backfill: services/legacy-bridge tailer.py). Rollback order matters:
# first the subject back to shadow, then purge the key, then scale the bridge up.
source "$(dirname "$0")/common.sh"
[[ "${SWITCH_APPROVED:-}" == "yes" ]] || { echo "refusing: set SWITCH_APPROVED=yes (the user's go-ahead for the event switch)"; exit 3; }
BRIDGE="${BRIDGE_RELEASE:-legacy-bridge-events}"
post_subject() { drv_bg post "url=http://$MAIN.$ING.svc/v1/health/settings" "json={\"event_subject\":\"$1\"}" | jq -r '.body.subject'; }
case "${1:-}" in
  switch)
    echo "(a) record: bridge cursor and legacy event count"; drv_json kv-get bucket=SI_LEGACY_BRIDGE key=events | tee "$LOCAL/bridge-cursor-before.json"
    echo "(b) bridge to 0"; helm upgrade "$BRIDGE" "$ROOT/deploy/legacy-bridge" -n "$ING" --reuse-values --set replicaCount=0 --wait >/dev/null && ok "bridge release scaled to 0"
    echo "(c) subject live"; S="$(post_subject live)"; [[ "$S" == "si.v1.health.event" ]] && ok "health-service now publishes to $S" || bad "unexpected subject $S"
    echo "(d) verify: a deliberate test condition is NOT injected on staging; wait for the next natural event or run G4 (approved) and watch the notifier's deliveries"
    ;;
  rollback)
    echo "(c) subject back to shadow"; S="$(post_subject shadow)"; [[ "$S" == "si.v1.health.shadow.event" ]] && ok "back on $S" || bad "unexpected subject $S"
    echo "cursor key purge (first-start semantics: no replay of the off period)"; drv_bg kv-purge-bridge-events-cursor | jq -c .
    helm upgrade "$BRIDGE" "$ROOT/deploy/legacy-bridge" -n "$ING" --reuse-values --set replicaCount=1 --wait >/dev/null && ok "bridge release scaled to 1"
    sleep 20
    N="$(drv_bg events-window "subjects=si.v1.health.event" hours=0.05 | jq '[.[]|select(.origin!="health-service")]|length')"
    echo "legacy events republished in the last 3 minutes: $N"; [[ "${N:-0}" -le 3 ]] && ok "no replay of the events written while the bridge was off" || bad "the bridge replayed $N events"
    ;;
  *) echo "usage: SWITCH_APPROVED=yes $0 switch|rollback"; exit 2;;
esac
finish
