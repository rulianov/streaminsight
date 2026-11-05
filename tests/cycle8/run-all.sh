#!/usr/bin/env bash
# Order of the cycle 8 cluster tests. 15 starts the 24 h soak (run it first, early); 16 evaluates it after 24 h; 99 cleans the scratch objects (the soak stays).
set -u
cd "$(dirname "$0")"
for t in 01-preconditions 15-soak-install 02-scratch-up 03-endpoint-parity 04-gate-a-counts 06-native-events 07-ordering-dedupe-poison 08-scratch-outages 08b-readiness-fallback 09-deletes-purge \
         10-v1-api 12-security-logs 05-bridge-restart-idempotency 13-legacy-impact 11-resources-hpa 14-rollout-rollback 19-final-state; do
  echo "=== $t"; ./$t.sh || echo "!!! $t failed"
done
echo "=== later: 16-soak-final.sh after the 24 h window, then 99-cleanup.sh"
