#!/usr/bin/env bash
# Gate G: probe-gateway 1.1.0 regression: legacy-engine paths equal legacy-core's, added p95 latency <= 15 ms. Bounded: LAT_S seconds (default 60), LAT_RPS per side (default 10).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
drv_checks d_g.py "${LAT_S:-60}" "${LAT_RPS:-10}"
finish
