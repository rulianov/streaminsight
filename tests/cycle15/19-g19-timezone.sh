#!/usr/bin/env bash
# G19 timezone: the HOST_REBOOT text is in `timezone.effective` of the notifier; with the scratch notifier switched to utc the next text is in UTC; notifier down -> the last known zone.
# Needs the scratch notifier of 10-g10-switch.sh (notification-service-c15 in the scratch namespace; the scratch health-service points notificationUrl at it).
source "$(dirname "$0")/common.sh"
echo "== G19"
SUBJ="si.v1.health.c15.shadow.event"; NOTIF="http://notification-service-c15.$SCR.svc"
post_tz() { drv_bg post "url=$NOTIF/v1/notifications/settings" "json={\"timezone\":\"$1\"}" | head -1 | jq -r '.body.timezone.effective'; }
reboot_text() {   # reboot_text <node> <file>
  listen_bg "$2" 40 "$SUBJ"; sleep 3; drv_bg play scenario=reboot "node=$1" n=8 interval=0.7 >/dev/null 2>&1; wait
  jq -r '.[]|select(.env.data.code=="HOST_REBOOT")|.env.data.message' "$2"
}
echo "effective zone now: $(post_tz server)"; sleep 62                   # the health-service caches the notifier's zone for 60 s
T1="$(reboot_text c15-tz1 "$LOCAL/g19-1.json")"; echo "$T1"
[[ "$T1" == *EST* || "$T1" == *EDT* ]] && ok "HOST_REBOOT text is in America/New_York (EST/EDT)" || bad "no EST/EDT in: $T1"
echo "switch the scratch notifier to utc: $(post_tz utc)"; sleep 62
T2="$(reboot_text c15-tz2 "$LOCAL/g19-2.json")"; echo "$T2"
[[ "$T2" == *UTC* ]] && ok "after the notifier switched to utc the next HOST_REBOOT text is in UTC" || bad "no UTC in: $T2"
echo "notifier down: scale it to 0, the last known zone (UTC) must stay"
KC scale deploy notification-service-c15 --replicas=0 >/dev/null; sleep 65
T3="$(reboot_text c15-tz3 "$LOCAL/g19-3.json")"; echo "$T3"
[[ "$T3" == *UTC* ]] && ok "notifier down: the last known zone is used" || bad "no UTC in: $T3"
KC scale deploy notification-service-c15 --replicas=2 >/dev/null; post_tz server >/dev/null
finish
