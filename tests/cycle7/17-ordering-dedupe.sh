#!/usr/bin/env bash
# Ordering and dedupe (design 3.3, 8.6) on the SCRATCH pipeline: Nats-Msg-Id dedupe, no-op upsert for the same (id, ts) with the acknowledgement kept, id reuse replaces and
# resets the acknowledgement, stream order is application order (raised / sync interleaving), src_seq monotonic. REAL service: natural-key duplicates none (04/06 cover it).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]]; then scr_up >/dev/null 2>&1 || { bad "scratch"; finish; exit 1; }; fi
sc_ctl "rate?n=2" >/dev/null; sleep 20; scr_wait_caught 60 >/dev/null || bad "scratch not caught up"
drv_checks d_dedupe.py --nats nats://si7s-nats:4222 --p si7s-api --schema alscratch
finish
