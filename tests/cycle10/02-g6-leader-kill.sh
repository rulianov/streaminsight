#!/usr/bin/env bash
# G6: 50 synthetic alarms (1 every 1.2 s, distinct sources c10-kill-*), rule P1, group_window_s 0, max_per_minute 60. Force-delete the leader at about alarm 15 and the new leader at
# about alarm 35. 0 duplicate bodies, item counts sum to 50, each subject once, ledger keys == item_keys, notify_indoubt_total == 0. 5 runs at random kill moments; a run with an
# in-doubt resend is reported and counted, more than 1 such run in 5 fails the gate. Then the same with `helm upgrade` (rollout) and `helm rollback`.
source "$(dirname "$0")/common.sh"
MODE="${MODE:-kill}"          # kill | upgrade | rollback
RUNS="${RUNS:-5}"
indoubt_runs=0
one_run() {   # one_run <n>
  local n="$1" prefix="c10-kill$1" log="$LOCAL/g6-$1.log" a b before; a=$((10 + RANDOM % 11)); b=$((30 + RANDOM % 11))
  echo "== run $n ($MODE): disturb at alarm $a and $b"
  mock_reset; settings channels=aaaaaaaa prefix="$prefix" n=50 extra='{"group_window_s":0,"max_per_minute":60}'
  before="$(indoubt_total)"
  drv_bg publish n=50 interval=1.2 prefix="$prefix" ledger="/tmp/g6-$n.json" > "$log" 2>&1 &
  local pid=$!
  wait_for 120 "alarm $a" grep -q "^published $a " "$log"; disturb 1
  wait_for 120 "alarm $b" grep -q "^published $b " "$log"; disturb 2
  wait "$pid"; wait_for 240 "outbox empty" outbox_idle; sleep 3
  local indoubt; indoubt=$(awk -v a="$(indoubt_total)" -v b="$before" 'BEGIN{print a-b}')
  if [[ "$indoubt" != 0 ]]; then indoubt_runs=$((indoubt_runs+1)); echo "  run $n: $indoubt in-doubt resend(s) (a rerun is advised, duplicates up to that count are tolerated)"; fi
  drv check-ledger ledger="/tmp/g6-$n.json" expect=50 allow_indoubt="${indoubt%.*}"
}
disturb() {   # disturb <k>
  case "$MODE" in
    kill) kill_pod "$(leader)";;
    upgrade) helm upgrade "$REL" "$ROOT/deploy/notification-service" -n "$SCR" -f "$CDIR/scratch-values.yaml" --reuse-values --set-string "podAnnotations.rollout=$(date +%s)$1" --wait=false >/dev/null;;
    rollback) helm rollback "$REL" 0 -n "$SCR" --wait=false >/dev/null 2>&1 || helm upgrade "$REL" "$ROOT/deploy/notification-service" -n "$SCR" -f "$CDIR/scratch-values.yaml" --reuse-values --set-string "podAnnotations.rollout=rb$(date +%s)" --wait=false >/dev/null;;
  esac
  sleep 2
}
for n in $(seq "$RUNS"); do one_run "$n"; done
if [[ $indoubt_runs -gt 1 ]]; then bad "$indoubt_runs of $RUNS runs had an in-doubt resend (more than 1 fails the gate)"; else ok "$indoubt_runs of $RUNS runs had an in-doubt resend (at most 1 allowed)"; fi
finish
