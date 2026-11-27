#!/usr/bin/env bash
# PURGE (explicitly approved by the user, 2026-11-05): delete the stale NATIVE rows (origin <> legacy, id >= idBase 1e9, ts-analysis file analyses) of the REAL scte35 database through the service's own
# POST /v1/admin/purge, narrowest scope (scope=analysis, one call per analysis id). Legacy-mirrored rows (id < idBase), other tables, legacy-core and alarms are never touched.
# Evidence (counts before/after by (stream_id, analysis_id)) is printed; save it into archive/cycles-0-25:docs/cycle8-test-results.md.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
wait_lag 60 || bad "not caught up"
drv_checks d_purge.py "${1:-run}"
sleep 3; echo "  stats after: $(pstats | jq -c .)"
finish
