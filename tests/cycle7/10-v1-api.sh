#!/usr/bin/env bash
# The additive /v1 API: full suite on the SCRATCH pipeline (rich data, > 65,535 rows for the xls limit, native probe rows, poison messages, ack/unack, purge) and a read-mostly
# run on the REAL service (paging, stats, report formats, one ack/unack round trip on 3 legacy ids that is undone).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]]; then scr_up >/dev/null 2>&1 || { bad "scratch"; finish; exit 1; }; fi
n=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .rows)
if [[ "$n" -lt 66000 ]]; then (drv d_tool.py http "http://si7s-legacy/ctl/burst?n=$((70000 - n))" >/dev/null 2>&1 &); sleep 100; fi
sc_ctl "rate?n=1" >/dev/null; scr_wait_caught 120 >/dev/null || bad "scratch not caught up"
echo "  --- scratch"; bg_start v1s d_v1.py --p si7s-api --l si7s-legacy --nats nats://si7s-nats:4222 --schema alscratch --big; bg_wait v1s 400 && bg_tally v1s || bad "scratch v1 run did not finish"
echo "  --- real service"; wait_lag 60 >/dev/null; drv_checks d_v1.py --real
finish
