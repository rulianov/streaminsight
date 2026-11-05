#!/usr/bin/env bash
# 10.8 bridge restart / crash resume, idempotency, no duplicates.
#  REAL bridge (legacy-bridge-scte35): 3 x pod delete (SIGTERM) and 1 x kill -9: KV state resumes (same window_start_ts, cursor never moves back), the service catches up, counts/(id,ts)/data equal SQL-L afterwards.
#  REAL ingest: 2 x rollout restart; REAL api: 1 x rollout restart; (id, ts) sets still equal, ingest cursor never moves back.
#  SCRATCH: BRIDGE_TEST_EXIT_AFTER_PUBLISH crash loop (acks received, KV not written, republish certain): the stream must not gain duplicates (Nats-Msg-Id); a second bridge on the same KV key exits 1.
#  The alarm bridge (legacy-bridge) is only observed, never touched.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
fault_begin bridge-restarts
tally() { while read -r l; do case "$l" in PASS*) ok "${l#PASS: }";; FAIL*) bad "${l#FAIL: }";; *) echo "  $l";; esac; done; }
NATS=nats://nats.streaminsight-data.svc:4222
counts_check() { # S U label
  local f out; f=$(mktemp)
  for i in 1 2 3 4; do sqll s_dump.py "$1" "$2" > "$f" 2>/dev/null && jq -e . "$f" >/dev/null 2>&1 && break; sleep 2; done
  out=$(K -n "$STG_NS" exec -i si8-drv -- python /work/d_counts.py "$1" "$2" "$3" < "$f" 2>&1); rm -f "$f"
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:\|only'
}
wait_lag 90 || bad "not caught up at start"
ab0=$(drv d_tool.py http http://legacy-bridge.streaminsight-ingest.svc.cluster.local/status | jq -c '{window_start_ts,published_total,tail_resets_total}')
kv0=$(drv d_nats.py $NATS kv SI_LEGACY_BRIDGE scte35); w0=$(jq .value.window_start_ts <<<"$kv0"); c0=$(jq .value.cursor_id <<<"$kv0"); echo "  KV scte35 before: $kv0"
for i in 1 2 3 4; do
  t0=$(now)
  if [[ $i -le 3 ]]; then KI delete pod -l app.kubernetes.io/name=legacy-bridge-scte35 --wait=true >/dev/null; how="SIGTERM (pod delete)"
  else KI exec deploy/legacy-bridge-scte35 -- sh -c 'kill -9 1' >/dev/null 2>&1; how="SIGKILL (container)"; fi
  sleep 2; KI wait --for=condition=Ready pod -l app.kubernetes.io/name=legacy-bridge-scte35 --timeout=120s >/dev/null 2>&1
  wait_lag 60 && ok "bridge restart $i ($how): ready and service current $(python3 -c "print(round($(now)-$t0))") s later" || bad "bridge restart $i: not caught up"
  kv=$(drv d_nats.py $NATS kv SI_LEGACY_BRIDGE scte35); w=$(jq .value.window_start_ts <<<"$kv"); c=$(jq .value.cursor_id <<<"$kv")
  [[ "$w" == "$w0" ]] && ok "restart $i: window_start_ts unchanged ($w): resumed from KV, no new first start (no backfill, no gap)" || bad "restart $i: window_start_ts $w0 -> $w"
  python3 -c "import sys; sys.exit(0 if $c >= $c0 else 1)" && ok "restart $i: cursor_id $c0 -> $c (never moves back)" || bad "restart $i: cursor moved back $c0 -> $c"
  c0=$c; sleep 15
done
# ingest x2 and api x1 rollout restarts
ls0=$(pstats | jq .last_seq)
for i in 1 2; do
  KS rollout restart deploy/scte35-service-ingest >/dev/null; KS rollout status deploy/scte35-service-ingest --timeout=180s >/dev/null 2>&1
  wait_lag 90 && ok "ingest rollout restart $i: ready and caught up" || bad "ingest restart $i: not caught up"
  ls=$(pstats | jq .last_seq); python3 -c "import sys; sys.exit(0 if $ls >= $ls0 else 1)" && ok "ingest restart $i: last_seq never moved back ($ls0 -> $ls)" || bad "last_seq moved back $ls0 -> $ls"; ls0=$ls
done
KS rollout restart deploy/scte35-service-api >/dev/null; KS rollout status deploy/scte35-service-api --timeout=180s >/dev/null 2>&1
[[ "$(KS get deploy scte35-service-api -o jsonpath='{.status.readyReplicas}')" -ge 2 ]] && ok "api rollout restart: >= 2 ready pods" || bad "api rollout restart"
echo "  alarm bridge before: $ab0 / after: $(drv d_tool.py http http://legacy-bridge.streaminsight-ingest.svc.cluster.local/status | jq -c '{window_start_ts,published_total,tail_resets_total}')"
sleep 12; wait_lag 60 >/dev/null; b=$(bstatus); wst=$(jq .window_start_ts <<<"$b"); U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
counts_check "$S" "$U" "after the restarts [window start, now-10s]"
# at most one EVENTS message per Nats-Msg-Id among the scte35 bridge messages since the window start (inside the 2 min window JetStream dedupes; beyond it the consumer is idempotent)
d=$(drv d_nats.py $NATS dupids 'si.v1.scte35.event'); echo "  Nats-Msg-Id duplicates in EVENTS: $d"
[[ "$(jq '.by_prefix["legacy-core"] // 0' <<<"$d")" == 0 ]] && ok "no duplicated Nats-Msg-Id among the bridge's si.v1.scte35.event messages in EVENTS" || bad "bridge Nats-Msg-Id duplicated: $d"
fault_end
# ---- SCRATCH: crash after the PubAcks
echo "  --- scratch: BRIDGE_TEST_EXIT_AFTER_PUBLISH"
scr_up >/dev/null 2>&1 && ok "scratch pipeline up" || { bad "scratch pipeline"; finish; exit 1; }
sc_ctl "rate?n=1" >/dev/null; sleep 20; scr_wait_caught 30 >/dev/null
SCR_BRIDGE_ENV='
        - { name: BRIDGE_TEST_EXIT_AFTER_PUBLISH, value: "1" }' scr_components >/dev/null 2>&1
sleep 70
rs=$(scr_restarts si8s-bridge); ec=$(KS get pod si8s-bridge -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode}'); echo "  crash loop: bridge restartCount=$rs, last exit code $ec"
[[ "$rs" -ge 2 && "$ec" == 137 ]] && ok "bridge crashed $rs times with exit 137 after the PubAcks (cursor not written)" || bad "no crash loop (restarts $rs, exit $ec)"
sc_ctl "rate?n=0" >/dev/null; sleep 2
dup=$(drv d_nats.py nats://si8s-nats:4222 dupids 'si.v1.scte35.event' | jq .duplicated_ids)
[[ "$dup" == 0 ]] && ok "no duplicate Nats-Msg-Id in the stream after $rs crash + republish cycles" || bad "$dup duplicated Nats-Msg-Id values"
scr_components >/dev/null 2>&1; scr_wait_caught 60 >/dev/null || bad "bridge did not recover"
drv d_cmp.py --wait 60 --label "after the crash loop ended" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally
dup=$(drv d_nats.py nats://si8s-nats:4222 dupids 'si.v1.scte35.event' | jq .duplicated_ids)
[[ "$dup" == 0 ]] && ok "still no duplicate Nats-Msg-Id after recovery" || bad "$dup duplicated after recovery"
m=$(scr_event_msgs); n=$(drv d_tool.py http http://si8s-api/v1/scte35/stats | jq .legacy_rows); [[ "$m" == "$n" ]] && ok "stream event messages ($m) == legacy rows in P ($n)" || bad "stream $m vs P $n"
# ---- SCRATCH: second bridge on the same KV key
sc_ctl "rate?n=3" >/dev/null
SP_RESTART=Never SP_ARGS='args: []' SP_MOUNTS='{ name: d, mountPath: /data, readOnly: true }, { name: t, mountPath: /tmp }' SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si8s-data, readOnly: true } }, { name: t, emptyDir: {} }' \
 SP_ENV='        - { name: BRIDGE_DB, value: /data/streamscope.db }
        - { name: BRIDGE_TABLES, value: scte35 }
        - { name: BRIDGE_NATS_URL, value: nats://si8s-nats:4222 }
        - { name: BRIDGE_KV_BUCKET, value: SI_LEGACY_BRIDGE }
        - { name: BRIDGE_HTTP_PORT, value: "8080" }' scr_pod si8s-bridge2 "$(lb_image)" 10001
for ((i=0;i<45;i++)); do ph=$(KS get pod si8s-bridge2 -o jsonpath='{.status.phase}'); [[ "$ph" == Failed || "$ph" == Succeeded ]] && break; sleep 2; done
ec=$(KS get pod si8s-bridge2 -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}')
echo "  second bridge: phase=$ph exit=$ec; first bridge restarts=$(scr_restarts si8s-bridge)"
if [[ "$ec" == 1 || "$(scr_restarts si8s-bridge)" -ge 1 ]]; then ok "two bridges on one KV key: a revision conflict ends one of them with exit 1 (second exit '$ec', first restarts $(scr_restarts si8s-bridge))"; else bad "no conflict detected"; fi
KS delete pod si8s-bridge2 --ignore-not-found >/dev/null 2>&1; sleep 20; sc_ctl "rate?n=0" >/dev/null; sleep 3
scr_wait_caught 60 >/dev/null; drv d_cmp.py --wait 60 --label "after the second-bridge conflict" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally
finish
