#!/usr/bin/env bash
# 10.8 dedupe by Nats-Msg-Id / event_uuid, id reuse, poison messages, stream order (scratch pipeline only).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
KS get pod si8s-api >/dev/null 2>&1 || scr_up >/dev/null 2>&1 || { bad "scratch pipeline"; finish; exit 1; }
sc_ctl "rate?n=1" >/dev/null; scr_wait_caught 60 >/dev/null || bad "scratch not caught up"
drv_checks d_dedupe.py --nats nats://si8s-nats:4222 --p si8s-api --ingest si8s-ingest
finish
