#!/usr/bin/env bash
# G10 switch and rollback, SCRATCH notifier: a scratch notification-service (si-c15-scratch, NT_HEALTH_SUBJECT = the scratch live subject, test mode redirect to the cycle 10 mock)
# receives the scratch health-service's events exactly once each after `event_subject=live`, and nothing in shadow mode. The bridge part of the rollback (events written by
# legacy-bridge-events while it was off must NOT be replayed) is exercised only at the real switch, 10b-switch-real.sh (needs the user's go-ahead).
# Needs: NT_IMAGE=<ecr>/streaminsight/notification-service:<tag>, the cycle 10 mock (tests/cycle10/mock-webhook).
source "$(dirname "$0")/common.sh"
: "${NT_IMAGE:?set NT_IMAGE to the notification-service image (repository:tag)}"
echo "== G10"
C10="$ROOT/tests/cycle10"
KC create configmap mock-webhook-src --from-file=server.py="$C10/mock-webhook/server.py" --dry-run=client -o yaml | KC apply -f - >/dev/null
IMAGE="$NT_IMAGE" envsubst < "$C10/mock-webhook/mock-webhook.yaml" | sed "s/si-c10-scratch/$SCR/g; s/cycle10-scratch/cycle15-scratch/g" | KC apply -f - >/dev/null
helm upgrade --install notification-service-c15 "$ROOT/deploy/notification-service" -n "$SCR" -f "$CDIR/scratch-notifier-values.yaml" \
  --set "image.repository=${NT_IMAGE%:*}" --set "image.tag=${NT_IMAGE##*:}" --wait --timeout 5m >/dev/null
wait_for 90 "scratch notifier leader" test -n "$(KC get lease notification-service-c15 -o jsonpath='{.spec.holderIdentity}' 2>/dev/null)"
D10() { KC exec -i si15-drv -- env SVC_URL="http://notification-service-c15.$SCR.svc" MOCK_URL="http://mock-webhook.$SCR.svc:8080" NT_DB_SCHEMA=c15notify python - "$@" < "$C10/lib10.py"; }
D10 mock-reset >/dev/null; D10 settings channels=aaaaaaaa 'extra={"health":true}' >/dev/null
count() { D10 mock-requests 2>/dev/null | head -1 | jq --arg s "$1" '[.[]|select((.body|fromjson?|tojson)|contains($s))]|length'; }
echo "-- shadow mode (default): nothing may reach the notifier"
drv_bg play scenario=hicpu node=c15-g10a n=8 interval=0.7 >/dev/null 2>&1; sleep 4
[[ "$(count "host CPU at 95%")" == 0 ]] && ok "shadow events never reach the scratch notifier" || bad "a shadow event was notified"
echo "-- live mode"
drv_bg post "url=http://$REL.$SCR.svc/v1/health/settings" 'json={"event_subject":"live"}' >/dev/null
sleep 3; drv_bg play scenario=hicpu node=c15-g10b n=8 interval=0.7 >/dev/null 2>&1; sleep 6
[[ "$(count "c15-g10b: host CPU at 95%")" == 1 || "$(count "host CPU at 95%")" == 1 ]] && ok "the scratch notifier received the HIGH_CPU event exactly once" || bad "HIGH_CPU notified $(count "host CPU at 95%") times"
echo "-- rollback to shadow: no more events at the notifier"
drv_bg post "url=http://$REL.$SCR.svc/v1/health/settings" 'json={"event_subject":"shadow"}' >/dev/null
sleep 3; N0="$(count "host")"; drv_bg play scenario=himem node=c15-g10c n=8 interval=0.7 >/dev/null 2>&1; sleep 6
[[ "$(count "host")" == "$N0" ]] && ok "after the rollback to shadow nothing new is notified" || bad "events still reach the notifier after the rollback"
echo "-- duplicates: restart the scratch leader during a live burst (outbox + Nats-Msg-Id + notifier dedupe)"
drv_bg post "url=http://$REL.$SCR.svc/v1/health/settings" 'json={"event_subject":"live"}' >/dev/null
L="$(leader)"; (drv_bg play scenario=oom node=c15-g10d n=8 interval=0.7 >/dev/null 2>&1) & sleep 3; KC delete pod "$L" --wait=false >/dev/null 2>&1; wait; sleep 15
[[ "$(count "terminated 3 process")" -le 1 ]] && ok "0 duplicates across the leader restart" || bad "duplicates: $(count "terminated 3 process")"
drv_bg post "url=http://$REL.$SCR.svc/v1/health/settings" 'json={"event_subject":"shadow"}' >/dev/null
finish
