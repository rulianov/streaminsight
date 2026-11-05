#!/usr/bin/env bash
# SH0 bring-up in the approved order: 6 multicast probes; ONE SRT probe; 15 minutes of read-only production watch (GET /api/status); the other SRT probes one by one at
# 5-minute spacing with a 5-minute watch each; RIST last. Stop rule (design 8.3): a production reconnect counter increase, or a status other than running, on the input of
# the probe just started within its watch window -> delete that probe at once and stop the bring-up (exit 3).
# Env: IMG (probe image), WATCH_FIRST_S (900), WATCH_S (300), STEP_S (300).
source "$(dirname "$0")/common.sh"
IMG="${IMG:?probe image}"; WATCH_FIRST_S="${WATCH_FIRST_S:-900}"; WATCH_S="${WATCH_S:-300}"
tools_up || { bad "tools pod"; finish; exit 1; }
PF="http://127.0.0.1:18080"
(KI port-forward svc/legacy-core 18080:80 >/dev/null 2>&1 &) ; sleep 3; trap 'pkill -f "port-forward svc/legacy-core 18080" 2>/dev/null' EXIT
sid() { KI get livesource "$1" -o jsonpath='{.spec.sourceId}'; }
pod_ready() { local p="probe-$1" i; for ((i=0;i<${2:-120};i+=3)); do [[ "$(KI get pod "$p" -o jsonpath='{.status.phase}' 2>/dev/null)" == Running ]] && return 0; sleep 3; done; return 1; }
pod_restarts() { KI get pod "probe-$1" -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null; }
kv_line() { drv d_kv.py SOURCE_STATE_SHADOW "$1" 2>/dev/null | grep "^KV $1 "; }
wait_running() { local cr="$1" i l; for ((i=0;i<${2:-90};i+=3)); do l=$(kv_line "$cr"); [[ "$l" == *" running "* ]] && { echo "$l"; return 0; }; sleep 3; done; echo "$l"; return 1; }
prod_field() { jq -r --arg id "$1" "(if type==\"object\" then .streams else . end)|map(select(.id==\$id))|.[0]|\"\\(.reconnects) \\(.status)\"" "$LOCAL/prod-$2.json"; }
start_probe() { echo "[$(date -u +%T)] start probe for $1"; prod_snapshot "base-$1" >/dev/null; fixture apply --image "$IMG" --bitrate-from-legacy "$PF" --only "$1" | sed 's/^/    /'; }
watch_prod() {   # watch_prod <cr> <seconds> : read-only production watch of the input's reconnect counter and status
  local cr="$1" secs="$2" id base t0 cur; id=$(sid "$cr"); base=$(prod_field "$id" base-$cr)   # baseline snapshot taken by start_probe BEFORE the pod exists
  t0=$(date +%s)
  while (( $(date +%s) - t0 < secs )); do
    sleep 30; prod_snapshot w >/dev/null || continue; cur=$(prod_field "$id" w)
    if [[ "$cur" != "$base" ]]; then
      echo "[$(date -u +%T)] STOP RULE: production $id changed from '$base' to '$cur' -> deleting probe-$cr"; fixture delete --only "$cr"; bad "production input $id changed after probe start ($base -> $cur)"; return 1
    fi
  done
  ok "production input $id unchanged for ${secs}s after probe start (reconnects/status: $cur)"
}
echo "[$(date -u +%T)] baseline production:"; prod_snapshot pre | awk '{print "   "$1,$2,$3}' | tr '\n' ';'; echo
# ---- 1. multicast
for cr in $CR_MULTICAST; do start_probe "$cr"; done
for cr in $CR_MULTICAST; do pod_ready "${cr}" 180 && ok "probe-$cr Running" || bad "probe-$cr not Running"; done
sleep 20
for cr in $CR_MULTICAST; do wait_running "$cr" 90 && ok "KV status running: $cr" || bad "KV not running: $cr"; done
sleep 120
for cr in $CR_MULTICAST; do [[ "$(pod_restarts "$cr")" == 0 ]] && ok "probe-$cr 0 restarts after 3 min" || bad "probe-$cr restarted"; done
# ---- 2. one SRT
first="ls-apbio-vdcm-patch-test-2d78b012b1"
start_probe "$first"; pod_ready "$first" 180 && ok "probe-$first Running" || bad "probe-$first not Running"
wait_running "$first" 120 && ok "KV status running: $first" || bad "KV not running: $first"
# ---- 3. 15 minute read-only production check
watch_prod "$first" "$WATCH_FIRST_S" || { finish; exit 3; }
# ---- 4. other SRT one by one
for cr in $CR_SRT; do
  [[ "$cr" == "$first" ]] && continue
  start_probe "$cr"; pod_ready "$cr" 180 && ok "probe-$cr Running" || bad "probe-$cr not Running"
  wait_running "$cr" 120 && ok "KV status running: $cr" || bad "KV not running: $cr"
  watch_prod "$cr" "$WATCH_S" || { finish; exit 3; }
done
# ---- 5. RIST last
for cr in $CR_RIST; do
  start_probe "$cr"; pod_ready "$cr" 180 && ok "probe-$cr Running" || bad "probe-$cr not Running"
  wait_running "$cr" 120 && ok "KV status running: $cr" || bad "KV not running: $cr"
  watch_prod "$cr" "$WATCH_S" || { finish; exit 3; }
done
echo "[$(date -u +%T)] bring-up complete"; date +%s > "$LOCAL/bringup-done-epoch"
drv d_kv.py
finish
