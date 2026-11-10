#!/usr/bin/env bash
# G9 shadow event parity (24 h on the real staging feed, run by the tester by hand after the MAIN release has run in shadow for 24 h): health-service shadow events vs the events
# legacy-bridge-events forwarded from legacy-core's own sampler on the same node, per hour and code: codes equal per hour, counter-event counts within +/-1 per code per hour (the
# sampling phase differs), and no shadow event is ever on the subject the notifier reads. Reads the EVENTS stream only.
source "$(dirname "$0")/common.sh"
echo "== G9"
HOURS="${HOURS:-24}"
drv_bg events-window "subjects=si.v1.health.event,si.v1.health.shadow.event" "hours=$HOURS" | grep -v '^-- ' > "$LOCAL/g9-window.json"     # the driver's "-- ..." trailer line is dropped (round 3: it broke json.load)
KC cp "$LOCAL/g9-window.json" si15-drv:/tmp/g9-window.json >/dev/null 2>&1
drv g9-compare file=/tmp/g9-window.json
check "the notifier subscribes to exactly si.v1.health.event" bash -c "kubectl -n $STG get deploy notification-service -o json | jq -e '.spec.template.spec.containers[0].env[]|select(.name==\"NT_HEALTH_SUBJECT\")|.value==\"si.v1.health.event\"'"
echo "legacy events in the window: $(jq '[.[]|select(.subject=="si.v1.health.event")]|length' "$LOCAL/g9-window.json"), shadow: $(jq '[.[]|select(.subject=="si.v1.health.shadow.event")]|length' "$LOCAL/g9-window.json")"
finish
