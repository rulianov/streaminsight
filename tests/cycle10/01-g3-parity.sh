#!/usr/bin/env bash
# G3 mock-webhook parity: >= 200 deliveries over 3 channel types, every body == json.dumps(render(...)) of the MONOLITH's render over the stored inputs.
source "$(dirname "$0")/common.sh"
mock_reset
settings channels=aaaaaaaa,bbbbbbbb,cccccccc prefix=c10-par n=80 extra='{"group_window_s":0,"max_per_minute":60}'
drv publish n=80 interval=1.1 prefix=c10-par ledger=/tmp/g3a.json | tail -1
wait_for 120 "outbox empty (par)" outbox_idle; sleep 3
settings channels=aaaaaaaa,bbbbbbbb,cccccccc prefix=c10-grp n=60 extra='{"group_window_s":5,"max_per_minute":60}'
drv publish n=60 interval=0.05 prefix=c10-grp ledger=/tmp/g3b.json | tail -1
wait_for 180 "outbox empty" outbox_idle
sleep 5
drv check-parity
finish
