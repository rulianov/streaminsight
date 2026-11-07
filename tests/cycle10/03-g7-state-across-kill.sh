#!/usr/bin/env bash
# G7: (a) repeat window 300 s, 5 alarms of one source, kill the leader mid-window -> exactly one digest "repeated 4x in 5 min"; (b) input down -> kill -> no second "Input down",
# exactly one "Input restored". The input part needs a scratch LiveSource (namespace si-c10-scratch) and the scripted feed of lib10 (legacy-style entries in SOURCE_STATE_C10).
source "$(dirname "$0")/common.sh"
echo "== (a) digest across a kill"
mock_reset; settings channels=aaaaaaaa prefix=c10-dig n=1 extra='{"repeat_window_s":300,"group_window_s":0}'
drv publish n=5 interval=2 prefix=c10-dig-01 same=1 ledger=/tmp/g7a.json | tail -1 &
wait_for 30 "first alarm sent" test "$(mock_count)" -ge 1
sleep 8; kill_pod "$(leader)"
wait; sleep 320
check "exactly one digest 'repeated 4× in 5 min'" body_count_is "repeated 4× in 5 min" 1
check "exactly two requests in total (the first alarm and the digest)" test "$(mock_count)" = 2
echo "== (b) input state across a kill"
cat <<YAML | KC apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: ls-c10-in-1, labels: { streaminsight.io/fixture: cycle10-scratch } }
spec: { sourceId: c10-in-1, displayName: c10-in-1, url: "srt://127.0.0.1:9?mode=caller", interface: "", enabled: true, expectedBitrateBps: 0, captureSeconds: 30, position: 9000, ringBuffer: memory,
        limits: { bitrateTolerancePercent: 15, dfMs: 50, pcrJitterMs: 25, pcrAccuracyAlarm: false }, link: { mode: caller, latencyMs: 120, encryptionBits: 0, ristBufferMs: 0 } }
YAML
mock_reset; settings channels=aaaaaaaa extra='{"input_state":true,"input_down_after_s":10,"inputs":["c10-in-1"]}'
specs='[{"cr":"ls-c10-in-1","id":"c10-in-1","name":"c10 input","packets":true}]'
drv_bg feed "specs=$specs" seconds=45 >/dev/null 2>&1 & fp=$!; wait "$fp"                              # healthy for 45 s (also lets the cold-start grace pass)
drv_bg feed 'specs=[{"cr":"ls-c10-in-1","id":"c10-in-1","name":"c10 input","packets":false}]' seconds=200 >/dev/null 2>&1 & fp=$!
wait_for 60 "Input down" body_count_is "Input down" 1
kill_pod "$(leader)"; sleep 60
check "still exactly one 'Input down' after the take-over" body_count_is "Input down" 1
kill "$fp" 2>/dev/null
drv_bg feed 'specs=[{"cr":"ls-c10-in-1","id":"c10-in-1","name":"c10 input","packets":true}]' seconds=40 >/dev/null 2>&1
check "exactly one 'Input restored'" body_count_is "Input restored" 1
KC delete livesource ls-c10-in-1 --ignore-not-found >/dev/null
finish
