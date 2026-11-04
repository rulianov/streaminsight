#!/usr/bin/env bash
# G4: probe-gateway pass-through parity with legacy-core and the thumbnail latency gate (bounded: LAT_S seconds, LAT_RPS per side).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
drv_checks d_gateway.py hbo sports1
top_start
drv_checks d_latency.py "${LAT_S:-120}" "${LAT_RPS:-20}"
top_stop; info() { echo "  $*"; }
info "CPU/memory peaks during the latency run: probe-gateway $(top_peak 'probe-gateway'), legacy-core $(top_peak 'legacy-core')"
finish
