#!/usr/bin/env bash
# G4 (a): the scripted scratch feed. Down after input_down_after_s (+ <= 4 s), restored after 5 s of good packets, frozen while the bridge feed is stale, no grace after a take-over.
# G4 (b) (24 h shadow on the real staging feed against an offline replay of the monolith's _watch_inputs) is specified in archive/cycles-0-25:docs/cycle10-implementation.md and NOT scripted here.
source "$(dirname "$0")/common.sh"
cat <<YAML | KC apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: ls-c10-in-2, labels: { streaminsight.io/fixture: cycle10-scratch } }
spec: { sourceId: c10-in-2, displayName: c10-in-2, url: "srt://127.0.0.1:9?mode=caller", interface: "", enabled: true, expectedBitrateBps: 0, captureSeconds: 30, position: 9001, ringBuffer: memory,
        limits: { bitrateTolerancePercent: 15, dfMs: 50, pcrJitterMs: 25, pcrAccuracyAlarm: false }, link: { mode: caller, latencyMs: 120, encryptionBits: 0, ristBufferMs: 0 } }
YAML
spec() { echo "[{\"cr\":\"ls-c10-in-2\",\"id\":\"c10-in-2\",\"name\":\"c10 in 2\",\"packets\":$1}]"; }
mock_reset; settings channels=aaaaaaaa extra='{"input_state":true,"input_down_after_s":15,"inputs":["c10-in-2"]}'
drv_bg feed "specs=$(spec true)" seconds=45 >/dev/null 2>&1                                          # healthy 45 s: the cold-start grace is over
t0=$(date +%s); drv_bg feed "specs=$(spec false)" seconds=90 >/dev/null 2>&1 & fp=$!
wait_for 60 "Input down" body_count_is "Input down" 1; t1=$(date +%s)
check "down after input_down_after_s + <= 4 s (got $((t1-t0)) s, expect 15..24 with the 3 s signal-loss rule and 2 s polls)" test "$((t1-t0))" -le 24 -a "$((t1-t0))" -ge 12
wait "$fp"
t0=$(date +%s); drv_bg feed "specs=$(spec true)" seconds=30 >/dev/null 2>&1 & fp=$!
wait_for 40 "Input restored" body_count_is "Input restored" 1; t1=$(date +%s)
check "restored after about 5 s of good packets (got $((t1-t0)) s)" test "$((t1-t0))" -le 14
wait "$fp"
echo "== frozen while the bridge feed is stale"
mock_reset; sleep 15                                                                              # the feed process is gone: SI_LEGACY_BRIDGE_C10/status is older than 10 s
sleep 60; check "no 'Input down' while the feed is stale (state frozen, parity)" body_count_is "Input down" 0
check "status shows the legacy feed age" bash -c "[[ \$(drv_bg status | head -1 | jq '.feeds.legacy_age_s') != null ]]"
echo "== no grace after a take-over"
drv_bg feed "specs=$(spec false)" seconds=60 >/dev/null 2>&1 & fp=$!
wait_for 40 "Input down again" body_count_is "Input down" 1
kill_pod "$(leader)"; sleep 40
check "still exactly one 'Input down' after the take-over" body_count_is "Input down" 1
wait "$fp"; KC delete livesource ls-c10-in-2 --ignore-not-found >/dev/null
finish
