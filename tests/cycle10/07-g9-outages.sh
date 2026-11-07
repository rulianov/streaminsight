#!/usr/bin/env bash
# G9 (scratch only, by NetworkPolicy on the scratch pods): NATS blocked 60 s -> the alarms of the window are delivered afterwards, 0 lost, no false input transitions;
# PostgreSQL blocked 60 s -> same, and the API answers 503 meanwhile. The policy is edited with kubectl and restored with `helm upgrade` at the end.
source "$(dirname "$0")/common.sh"
orig="$(KC get networkpolicy "$REL" -o json | jq -c '.spec.egress[1].ports')"
block() { KC patch networkpolicy "$REL" --type json -p "[{\"op\":\"replace\",\"path\":\"/spec/egress/1/ports\",\"value\":[{\"protocol\":\"TCP\",\"port\":$1}]}]" >/dev/null; }   # keep ONLY this port
restore() { KC patch networkpolicy "$REL" --type json -p "[{\"op\":\"replace\",\"path\":\"/spec/egress/1/ports\",\"value\":$orig}]" >/dev/null; }
trap restore EXIT
for what in nats postgres; do
  keep=$([[ $what == nats ]] && echo 5432 || echo 4222)
  echo "== $what blocked for 60 s"
  mock_reset; settings channels=aaaaaaaa prefix=c10-out n=30 extra='{"group_window_s":0,"max_per_minute":60}'
  drv_bg publish n=30 interval=2 prefix=c10-out ledger=/tmp/g9-$what.json > "$LOCAL/g9-$what.log" 2>&1 &
  pid=$!; sleep 10; block "$keep"; sleep 60
  if [[ $what == postgres ]]; then
    code="$(KC exec si10-drv -- python -c "
import urllib.request,urllib.error
try: print(urllib.request.urlopen('http://$REL.$SCR.svc/api/notifications',timeout=15).status)
except urllib.error.HTTPError as e: print(e.code)
except Exception as e: print('timeout')" 2>/dev/null)"
    check "API answers 503 (or times out) while PostgreSQL is unreachable (got $code)" bash -c "[[ '$code' == 503 || '$code' == timeout ]]"
  fi
  restore; wait "$pid"; wait_for 240 "outbox empty" outbox_idle; sleep 5
  drv check-ledger ledger=/tmp/g9-$what.json expect=30
done
check "no false input transition notifications" body_count_is "Input down" 0
finish
