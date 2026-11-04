#!/usr/bin/env bash
# 8.5 live latency: (b) end to end through P for LAT_S (1800) s, polling every 250 ms; every new (id, ts) visible < 3 s after its `ts`; (a) server side received_at - ts.
# Run outside fault windows (no restarts / outages of the real bridge or ingest while it runs). MODE=bg starts it in the cluster and returns (collect with MODE=collect).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
LAT_S="${LAT_S:-1800}"
case "${MODE:-run}" in
  bg) bg_start latency d_latency.py --seconds "$LAT_S"; echo "started in the cluster: ${LAT_S} s; collect with MODE=collect $0"; exit 0;;
  collect) bg_wait latency $((LAT_S + 120)) && bg_tally latency || bad "latency run not finished";;
  *) bg_start latency d_latency.py --seconds "$LAT_S"; bg_wait latency $((LAT_S + 120)) && bg_tally latency || bad "latency run not finished";;
esac
finish
