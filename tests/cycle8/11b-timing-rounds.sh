#!/usr/bin/env bash
# P vs L timing gate (p95 <= 1.2 x L) re-measured over several rounds on the REAL pipeline, GET only, bounded (R rounds x N alternating requests, default 5 x 40). Q2 on the same window gives identical
# bodies; unfiltered Q2 and facets are reported with their payload sizes (L holds history older than window_start_ts that the service deliberately does not mirror: no backfill).
# With --r si8s-ref also P vs R (the baseline Store on exactly the rows of P): identical data.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
wait_lag 60 || bad "not caught up"
wst=$(bstatus | jq .window_start_ts)
echo "  window_start_ts $wst; P stats $(pstats | jq -c '{rows,legacy_rows,native_rows}')"
drv_checks d_load.py rounds "${ROUNDS:-5}" "${N:-40}" "$wst" "$@"
finish
