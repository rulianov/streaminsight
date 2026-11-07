#!/usr/bin/env bash
# Order of the cycle 9 cluster tests. 15 starts the 24 h soak (run it first, early); 16 evaluates it after 24 h; 99 cleans the scratch objects (the soak stays).
# Not in the list (need the user's approval, design 11): 07b-synthetic-2000.sh (Q5), route-enable.sh (Q2, Q3).
set -u
cd "$(dirname "$0")"
for t in 01-preconditions 02-spikes 15-soak-install 03-scratch-up 04-ingest-parity 05-endpoint-parity 06-receiver-restart 07-lag 08-retention-rollup 09-failures 10-sizes 14-v1-api \
         13-legacy-impact 11-rollout-rollback 12-hpa-pdb 19-final-state; do
  echo "=== $t"; ./$t.sh || echo "!!! $t failed"
done
echo "=== later: 16-soak-final.sh after the 24 h window, then 99-cleanup.sh"
