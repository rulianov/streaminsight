#!/usr/bin/env bash
# 8.3 items 2-5: byte parity of /api/alarms/list|summary|timeline|facets and /api/alarms between legacy-core (L) and alarm-service (P), through the Service (route off).
# (a) REAL data: staging legacy-core vs the real alarm-service, windows full/2h/1h/15m/1m clamped to the bridge window. Run again after the 2 h mark (GATE_A_MIN_S).
# (b) RICH data on the SCRATCH pipeline (mixed-case streams, NULL pids, 6 codes, 3 priorities, up to ~5 alarms/s, writer paused while comparing): baseline ApiHandler on a
#     scratch SQLite vs the real service image on PostgreSQL. (c) equal-ts ties: information only (the real table holds none).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
age=$(python3 -c "import time;print(int(time.time()-$(bstatus | jq .window_start_ts)))")
echo "  bridge window age: ${age} s (Gate A needs >= ${GATE_A_MIN_S} s for the 2 h window)"
wait_lag 120 || bad "not caught up"
drv_checks d_parity.py --windows full,2h,1h,15m,1m
[[ $age -ge $GATE_A_MIN_S ]] && ok "window age >= ${GATE_A_MIN_S} s: the 2 h window was a full 2 h" || echo "  NOTE: window younger than ${GATE_A_MIN_S} s, windows were clamped (Gate A not complete; rerun later)"
if [[ -z "${SKIP_SCRATCH:-}" ]]; then
  source "$CDIR/scratch.sh"
  if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]]; then scr_up && ok "scratch pipeline up" || { bad "scratch pipeline"; finish; exit 1; }; fi
  sc_ctl "rate?n=5" >/dev/null; sleep "${SCR_FILL_S:-120}"; sc_ctl "rate?n=0" >/dev/null; sleep 5
  wait_lag 60 >/dev/null; drv d_tool.py caughtup si7s-bridge si7s-api >/dev/null && ok "scratch pipeline caught up with the writer paused" || bad "scratch not caught up"
  echo "  --- (b) rich scratch data"; drv_checks d_parity.py --l si7s-legacy --p si7s-api --b si7s-bridge --windows full,15m,1m
  echo "  --- (c) equal-ts ties (information)"
  sc_ctl "ties?on=1" >/dev/null; sc_ctl "rate?n=5" >/dev/null; sleep 60; sc_ctl "rate?n=0" >/dev/null; sc_ctl "ties?on=0" >/dev/null; sleep 5; drv d_tool.py caughtup si7s-bridge si7s-api >/dev/null
  drv d_parity.py --l si7s-legacy --p si7s-api --b si7s-bridge --windows 1m --ties 2>&1 | grep 'info: \[' | sed 's/^/  /'
  sc_ctl "rate?n=2" >/dev/null
fi
finish
