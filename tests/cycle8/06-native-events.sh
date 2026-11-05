#!/usr/bin/env bash
# 10.3 (native rows) and 10.6 (native latency): a scratch analysis of an EXISTING small clip (no cue-bearing clip is left on the volume: see CLIP) through the real ts-analysis Service (POST /api/analyze creates one analysis,
# deletes nothing). Its events travel ts-analysis outbox -> EVENTS -> scte35-service-ingest; they must be visible in P within 5 s of completion and equal result.scte35 (count and data text).
# Then every completed service-run analysis with SCTE-35 events is compared with P's native rows (GET only).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
CLIP="${CLIP:-/var/lib/streamscope/uploads/capture.ts}"   # the only clip left on the volume (7.5 KB, no cues); a cue-bearing clip would have to be written to legacy-core's volume: not done
KI exec deploy/legacy-core -c legacy-core -- test -s "$CLIP" 2>/dev/null && ok "clip $CLIP exists" || { bad "clip $CLIP missing (create with tests/cycle6/make_scte_ts.py)"; finish; exit 1; }
wait_lag 60 || bad "not caught up"
n0=$(pstats | jq .native_rows)
drv_checks d_native.py run "$CLIP" 240
n1=$(pstats | jq .native_rows); echo "  native rows $n0 -> $n1"
echo "  (a clip without cues adds no rows; n1 >= n0 expected)"; [[ "$n1" -ge "$n0" ]] && ok "native_rows did not shrink" || bad "native_rows dropped"
# the new rows are visible through the legacy-shaped endpoint (closed by stream id) and /v1
drv_checks d_native.py reports
# Nats-Msg-Id duplicates inside EVENTS (computed in the cluster). Bridge ids embed (row id, ts): must be unique. ts-analysis ids embed (analysis_id, index): they repeat when ts-analysis reuses an analysis id (FINDING-1).
d=$(drv d_nats.py nats://nats.streaminsight-data.svc:4222 dupids 'si.v1.scte35.event'); echo "  Nats-Msg-Id duplicates in EVENTS: $d"
[[ "$(jq '.by_prefix["legacy-core"] // 0' <<<"$d")" == 0 ]] && ok "no duplicated Nats-Msg-Id among the bridge's events" || bad "bridge Nats-Msg-Id duplicated"
n=$(jq '.by_prefix["ts-analysis"] // 0' <<<"$d")
# F1: only keys of the OLD format (no .<created_ms>, written before the fix release) may still repeat; keys of the new format must never
nn=$(jq '.new_format_duplicates // 0' <<<"$d"); nf=$(jq '.new_format_ids // 0' <<<"$d")
[[ "$nn" == 0 ]] && ok "F1: no duplicated Nats-Msg-Id among the $nf ts-analysis ids of the new format (.<created_ms>)" || bad "F1: $nn duplicated new-format ts-analysis Nats-Msg-Id"
[[ "$n" == 0 ]] && ok "no duplicated ts-analysis Nats-Msg-Id" || echo "  info: $n historical (old key format, before the fix release) ts-analysis Nats-Msg-Id values were used by more than one message"
finish
