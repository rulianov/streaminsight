#!/usr/bin/env bash
# 1.0.2 regression: pooled read connections and the row encode memo must never serve stale data (SCRATCH pipeline only, schema scscratch). See d_fresh.py.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
KS get pod si8s-api >/dev/null 2>&1 || scr_up >/dev/null 2>&1 || { bad "scratch pipeline"; finish; exit 1; }
drv_checks d_fresh.py --iterations "${ITER:-15}"
finish
