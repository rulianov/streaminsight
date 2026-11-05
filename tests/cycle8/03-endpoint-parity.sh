#!/usr/bin/env bash
# 10.4 parity of GET /api/scte35 and /api/scte35/facets (bytes, status, headers, errors, filters, limits):
#   A. scratch pipeline: P = L exactly, on data written by the baseline Store (mixed case streams, ties, crc_ok false, file: rows, NULL pid), writer stopped first
#   B. real pipeline: P = R (baseline on the in-scope rows) for the 20 recorded queries + errors + random matrix; P = L where the answer holds no native row
# usage: 03-endpoint-parity.sh [scratch|real|both]   (real windows: PARITY_WINDOWS, default full,6h,1h,15m)
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
MODE="${1:-both}"
if [[ $MODE != real ]]; then
  echo "== A. scratch pipeline: P = L"
  sc_ctl "ties?on=1" >/dev/null; sc_ctl "rate?n=8" >/dev/null; sleep 60
  sc_ctl "rate?n=0" >/dev/null; sleep 8
  wait_lag 2 >/dev/null 2>&1; t=$(scr_wait_caught 90) && ok "scratch caught up after the writer stopped" || bad "scratch not caught up"
  rows=$(sc_ctl status | jq .rows); echo "  scratch legacy rows: $rows"; sleep 21      # one anti-entropy period: proves convergence, then compare
  [[ "$(drv d_tool.py http http://si8s-api/v1/scte35/stats | jq .mismatched_blocks)" == 0* ]] && ok "scratch antientropy_mismatched_blocks 0" || bad "scratch mismatched blocks"
  drv_checks d_parity.py scratch --l si8s-legacy --p si8s-api --b si8s-bridge --windows full,1h --random 300 --facet-rounds 3
  # row counts / ties actually present?
  drv d_tool.py http "http://si8s-legacy/api/scte35?limit=10000" | jq -r '"  info: scratch rows \(length), equal-ts pairs \([group_by(.ts)[]|select(length>1)]|length), crc_ok=false rows \([.[]|select(.data.crc_ok==false)]|length), streams \([.[].stream_id]|unique|length)"'
fi
if [[ $MODE != scratch ]]; then
  echo "== B. real pipeline: P = R (= L where closed)"
  scr_ref_up >/dev/null 2>&1 || KS get pod si8s-ref >/dev/null 2>&1 || { bad "reference pod missing: run 02-scratch-up.sh"; finish; exit 1; }
  drv_checks d_parity.py real --r si8s-ref --windows "${PARITY_WINDOWS:-full,6h,1h,15m}" --random 150
fi
finish
