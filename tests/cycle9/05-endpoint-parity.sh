#!/usr/bin/env bash
# G4 /series, G5 /bitrates, G6 /srt, G17 /api/metrics. Real: P (metrics-service-api) against L (legacy-core) for closed windows inside the bridge window (15 min, 1 h, 6 h, 24 h; 20 random offsets per stream,
# all streams) and live windows with tolerance. Scratch: P against the stand-in (= the reference R, baseline code on the same rows), byte for byte, with live workers. Windows older than the bridge window
# are NOT compared (no backfill, plan 9.0).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
drv_checks d_parity.py real --ref L --windows "${WINDOWS:-15m,1h,6h,24h}" --random "${RANDOMS_N:-20}"
if KS get pod si9s-api >/dev/null 2>&1; then
  drv_checks d_parity.py scratch --ref si9s-legacy:80 --p si9s-api:80 --windows 5m,15m,1h --random 20
fi
finish
