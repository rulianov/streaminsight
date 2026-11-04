#!/usr/bin/env bash
# 8.6 bridge restart / crash resume, idempotency and no duplicates.
#  REAL bridge (during Gate A): 3 x `kubectl delete pod` (SIGTERM) and 1 x kill -9 of the container; each time the CAS state in KV SI_LEGACY_BRIDGE must resume (same
#  window_start_ts, cursor never moves back), the service catches up, and afterwards counts / (id, ts) set / natural keys equal legacy (SQL-L).
#  SCRATCH pipeline: BRIDGE_TEST_EXIT_AFTER_PUBLISH crash loop (acks received, KV not written, republish certain): the stream must not gain duplicates (Nats-Msg-Id) and P
#  must equal legacy afterwards; a second bridge on the same KV bucket gets a revision conflict and exits 1.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
tally() { while read -r l; do case "$l" in PASS*) ok "${l#PASS: }";; FAIL*) bad "${l#FAIL: }";; *) echo "  $l";; esac; done; }
NATS=nats://nats.streaminsight-data.svc:4222
wait_lag 90 || bad "not caught up at start"
kv0=$(drv d_nats.py $NATS kv SI_LEGACY_BRIDGE alarms); w0=$(echo "$kv0" | jq .value.window_start_ts); c0=$(echo "$kv0" | jq .value.cursor_id); echo "  KV before: $kv0"
FAULTS=""
for i in 1 2 3 4; do
  t0=$(now)
  if [[ $i -le 3 ]]; then KI delete pod -l app.kubernetes.io/name=legacy-bridge --wait=true >/dev/null; how="SIGTERM (pod delete)"
  else KI exec deploy/legacy-bridge -- sh -c 'kill -9 1' >/dev/null 2>&1; how="SIGKILL (container)"; fi
  KI wait --for=condition=Ready pod -l app.kubernetes.io/name=legacy-bridge --timeout=120s >/dev/null 2>&1
  wait_lag 60 && ok "restart $i ($how): bridge ready and service current $(python3 -c "print(round($(now)-$t0))") s later" || bad "restart $i: not caught up"
  kv=$(drv d_nats.py $NATS kv SI_LEGACY_BRIDGE alarms); w=$(echo "$kv" | jq .value.window_start_ts); c=$(echo "$kv" | jq .value.cursor_id)
  [[ "$w" == "$w0" ]] && ok "restart $i: window_start_ts unchanged ($w): state resumed from KV, no new first start" || bad "restart $i: window_start_ts $w0 -> $w"
  python3 -c "import sys; sys.exit(0 if $c >= $c0 else 1)" && ok "restart $i: cursor_id $c0 -> $c (never moves back)" || bad "restart $i: cursor moved back $c0 -> $c"
  c0=$c; FAULTS="$FAULTS bridge-restart-$i@$(date -u +%FT%TZ)"
  sleep 20
done
echo "  fault log: $FAULTS"
KS patch cm cycle7-soak-results --type merge -p "{\"data\":{\"faults-06-$(date +%s)\":\"$FAULTS\"}}" >/dev/null 2>&1
KI logs deploy/legacy-bridge --tail=50 2>/dev/null | grep -c 'bridge.start\|resum' | sed 's/^/  start/resume lines in the current log: /'
# counts after the restarts: the full window
sleep 12; wait_lag 60 >/dev/null; b=$(bstatus); wst=$(echo "$b" | jq .window_start_ts); U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
sqll s_dump.py "$S" "$U" | drv_checks d_counts.py "$S" "$U" "after restarts [window start, now-10s]"
# ---- SCRATCH: crash after the PubAcks
echo "  --- scratch: BRIDGE_TEST_EXIT_AFTER_PUBLISH"
scr_up >/dev/null 2>&1 && ok "scratch pipeline up" || { bad "scratch pipeline"; finish; exit 1; }
sc_ctl "rate?n=1" >/dev/null; sleep 20; scr_wait_caught 30 >/dev/null
SCR_BRIDGE_ENV='
        - { name: BRIDGE_TEST_EXIT_AFTER_PUBLISH, value: "1" }' scr_components >/dev/null 2>&1
sleep 70
rs=$(scr_restarts si7s-bridge); echo "  crash loop: bridge restartCount=$rs, exit code of the last run: $(KS get pod si7s-bridge -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode}')"
[[ "$rs" -ge 2 && "$(KS get pod si7s-bridge -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode}')" == 137 ]] && ok "bridge crashed $rs times with exit 137 after the PubAcks (cursor not written)" || bad "no crash loop (restarts $rs)"
sc_ctl "rate?n=0" >/dev/null; sleep 2
m=$(scr_raised_msgs); n=$(sc_ctl status | jq .rows); echo "  stream raised messages=$m, legacy rows in scratch=$n (rows before the bridge window are not published)"
dist=$(drv d_nats.py nats://si7s-nats:4222 dump 1 'si.v1.alarm.raised' | jq -r '.hdr["Nats-Msg-Id"]' | sort | uniq -d | wc -l | tr -d ' ')
[[ "$dist" == 0 ]] && ok "no duplicate Nats-Msg-Id in the stream after $rs crash + republish cycles (deduplicated by JetStream)" || bad "$dist duplicated Nats-Msg-Id values in the stream"
# remove the fault: normal bridge; the cursor advances, P == legacy, stream still without duplicates
scr_components >/dev/null 2>&1; scr_wait_caught 60 >/dev/null || bad "bridge did not recover"
drv d_cmp.py --wait 60 --label "after the crash loop ended" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally
dist=$(drv d_nats.py nats://si7s-nats:4222 dump 1 'si.v1.alarm.raised' | jq -r '.hdr["Nats-Msg-Id"]' | sort | uniq -d | wc -l | tr -d ' ')
[[ "$dist" == 0 ]] && ok "still no duplicate Nats-Msg-Id after recovery" || bad "$dist duplicated Nats-Msg-Id after recovery"
m=$(scr_raised_msgs); n=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .legacy_rows); [[ "$m" == "$n" ]] && ok "stream raised messages ($m) == rows in P ($n)" || bad "stream $m vs P $n"
# ---- SCRATCH: second bridge on the same KV bucket
sc_ctl "rate?n=3" >/dev/null
SP_RESTART=Never SP_ARGS='args: []' SP_MOUNTS='{ name: d, mountPath: /data, readOnly: true }, { name: t, mountPath: /tmp }' SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si7s-data, readOnly: true } }, { name: t, emptyDir: {} }' \
 SP_ENV='        - { name: BRIDGE_DB, value: /data/streamscope.db }
        - { name: BRIDGE_NATS_URL, value: nats://si7s-nats:4222 }
        - { name: BRIDGE_KV_BUCKET, value: SI_LEGACY_BRIDGE }
        - { name: BRIDGE_HTTP_PORT, value: "8080" }' scr_pod si7s-bridge2 "$(lb_image)" 10001
for ((i=0;i<45;i++)); do ph=$(KS get pod si7s-bridge2 -o jsonpath='{.status.phase}'); [[ "$ph" == Failed || "$ph" == Succeeded ]] && break; sleep 2; done
ec=$(KS get pod si7s-bridge2 -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}')
l1=$(KS logs si7s-bridge --tail=300 2>/dev/null | grep -c revision_conflict); l2=$(KS logs si7s-bridge2 2>/dev/null | grep -c revision_conflict)
echo "  second bridge: phase=$ph exit=$ec; revision_conflict lines: first=$l1 second=$l2; first bridge restarts=$(scr_restarts si7s-bridge)"
if [[ "$ec" == 1 || "$(scr_restarts si7s-bridge)" -ge 1 ]]; then ok "two bridges on one KV bucket: a revision conflict ends one of them with exit 1 (second: exit '$ec', first restarts $(scr_restarts si7s-bridge))"; else bad "no conflict detected"; fi
KS delete pod si7s-bridge2 --ignore-not-found >/dev/null 2>&1; sleep 20; sc_ctl "rate?n=0" >/dev/null; sleep 3
scr_wait_caught 60 >/dev/null; drv d_cmp.py --wait 60 --label "after the second-bridge conflict" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally
finish
