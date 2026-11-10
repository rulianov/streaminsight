#!/usr/bin/env bash
# Starts the unattended density block as ONE in-cluster driver Job (stages P, D5, D20, D50 in sequence, stopping at the first stage that does not pass) and RETURNS.
# Nothing here is a workstation loop: the Job, the guard and the reaper run in the cluster. Progress:
#   kubectl -n si-c14-bench get cm c14-guard -o yaml        kubectl -n si-c14-bench logs -f job/c14-driver-p-d5-d20-d50
# Whole benchmark order (design section 8): 00-g0 -> [03-node-prep (A2)] -> 05-setup (A1) -> 10-g1 -> run-all (P, D5, D20, D50) -> [35-m (A2)] -> 45-s -> 50-r -> 41 C1
#   -> [40-c2-pilot, 41 C2-C4 (A4)] -> [60-t, 70-g10 (A6)] -> 90-final. Evaluate afterwards with 20-p-overhead.sh / 30-d-density.sh in EVALUATE mode (C14_EVALUATE_ONLY=yes).
# Stop at any time: 99-cleanup.sh --level 1 --execute
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "start the unattended density block (stages P, D5, D20, D50)"
[ "$(guard_state)" = run ] || { echo "guard state '$(guard_state)': not starting" >&2; exit 2; }
run_stage "${C14_STAGE_SEQUENCE:-P,D5,D20,D50}" || { echo "could not start the driver Job" >&2; exit 1; }
echo "started; returning. The driver stops at the first stage that does not pass; the guard aborts and tears down on a breach."
