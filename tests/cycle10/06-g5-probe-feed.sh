#!/usr/bin/env bash
# G5 (needs cycle 13 PASS): probe feed. Scripted variant on the scratch bucket: a scratch LiveSource with record=probe + engine=probe fed by probe-shaped entries (engine_hint=probe,
# active, not shadow, published_at). Entry stops -> "restarting" -> Input down after the delay; resumes -> restored; flipping the record annotation both ways causes no spurious transition.
# The variant with the REAL cycle 13 fixture source (stop its in-cluster generator, delete the probe pod) is run by the tester on the main-like release; see archive/cycles-0-25:docs/cycle10-implementation.md.
source "$(dirname "$0")/common.sh"
mkcr() { cat <<YAML | KC apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: ls-c10-in-3, labels: { streaminsight.io/fixture: cycle10-scratch }, annotations: { streaminsight.io/engine: $1, streaminsight.io/record: $2 } }
spec: { sourceId: c10-in-3, displayName: c10-in-3, url: "srt://127.0.0.1:9?mode=caller", interface: "", enabled: true, expectedBitrateBps: 0, captureSeconds: 30, position: 9002, ringBuffer: memory,
        limits: { bitrateTolerancePercent: 15, dfMs: 50, pcrJitterMs: 25, pcrAccuracyAlarm: false }, link: { mode: caller, latencyMs: 120, encryptionBits: 0, ristBufferMs: 0 } }
YAML
}
spec() { echo "[{\"cr\":\"ls-c10-in-3\",\"id\":\"c10-in-3\",\"name\":\"c10 in 3\",\"packets\":$1,\"probe\":true,\"gone\":${2:-false}}]"; }
mock_reset; settings channels=aaaaaaaa extra='{"input_state":true,"input_down_after_s":15,"inputs":["c10-in-3"]}'
mkcr probe probe
drv_bg feed "specs=$(spec true)" seconds=45 >/dev/null 2>&1
drv_bg feed "specs=$(spec false)" seconds=60 >/dev/null 2>&1 & fp=$!
wait_for 60 "Input down (no packets)" body_count_is "Input down" 1; wait "$fp"
drv_bg feed "specs=$(spec true)" seconds=30 >/dev/null 2>&1 & fp=$!
wait_for 40 "restored" body_count_is "Input restored" 1; wait "$fp"
echo "== the probe pod disappears: entry stale -> restarting -> down after the delay"
mock_reset; drv_bg feed "specs=$(spec true)" seconds=45 >/dev/null 2>&1
drv_bg feed "specs=$(spec true true)" seconds=60 >/dev/null 2>&1
check "a probe that vanished is reported down (Receiver restarting)" body_count_is "Receiver restarting" 1
echo "== flipping record both ways: no spurious transition"
drv_bg feed "specs=$(spec true)" seconds=30 >/dev/null 2>&1      # first let the vanished probe come back (state up), so that the flip stage starts from a settled state
mock_reset; drv_bg feed "specs=$(spec true)" seconds=20 >/dev/null 2>&1 & fp=$!
sleep 6; mkcr probe legacy; sleep 6; mkcr probe probe; wait "$fp"
check "no notification caused by the flips" test "$(mock_count)" = 0
KC delete livesource ls-c10-in-3 --ignore-not-found >/dev/null
finish
