#!/usr/bin/env bash
# 10.11 (without the gateway, route stays OFF): a 5 rps loop through the Service (in-cluster) over Q1 / Q2 / facets while
#   R1  helm upgrade scte35-service with a forced rollout (podAnnotations.rollout, same image) -> rolling update, pre-upgrade migrate hook   -> 0 non-2xx
#   R2  helm rollback scte35-service to the previous revision                                                                                -> 0 non-2xx
#   R3  legacy-bridge-scte35: helm upgrade (forced rollout) + helm rollback + helm uninstall + reinstall from the saved values: state is kept in KV (same window_start_ts), no backfill,
#       no duplicates, counts equal SQL-L afterwards, the alarm bridge release and status are unaffected.
# route.enabled stays false throughout (values are reused). Releases touched: scte35-service and legacy-bridge-scte35 only.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
wait_lag 60 || bad "not caught up"
S_REV0=$(rev_of $STG_NS $SC_REL); img0=$(sc_image)
ab0=$(drv d_tool.py http http://legacy-bridge.streaminsight-ingest.svc.cluster.local/status | jq -c '{window_start_ts,version,last_error}')
loop() { # label seconds ; returns after the loop ended
  local now=$(date +%s); local path
  bg_start "$1" d_load.py rps 5 "$2" "/api/scte35?since=$((now-1800))&limit=2000"
}
loop_all() { # run three sequential 5-rps loops in the background pod in parallel via three bg jobs
  bg_start "rl-q1" d_load.py rps 3 "$1" "/api/scte35?limit=2000"
  bg_start "rl-q2" d_load.py rps 2 "$1" "/api/scte35/facets"
}
wait_loops() { bg_wait rl-q1 $(( $1 + 90 )); bg_wait rl-q2 90; bg_tally rl-q1; bg_tally rl-q2; }
echo "  --- R1 rolling update under load (helm upgrade, forced rollout)"
loop_all 90; sleep 8
t0=$(now); HELM upgrade $SC_REL "$ROOT/deploy/scte35-service" -n $STG_NS --reset-then-reuse-values --set-string podAnnotations.rollout="$(date +%s)" --wait --timeout 240s >/dev/null 2>&1 && ok "helm upgrade (rev $(rev_of $STG_NS $SC_REL)) rolled out in $(python3 -c "print(round($(now)-$t0))") s" || bad "helm upgrade failed"
wait_loops 90
[[ "$(sc_image)" == "$img0" ]] && ok "image unchanged by the forced rollout" || bad "image changed"
[[ "$(HELM -n $STG_NS get values $SC_REL -o json | jq -r '.route.enabled')" == false ]] && ok "route.enabled still false after the upgrade" || bad "route.enabled changed!"
KS rollout status deploy/scte35-service-ingest --timeout=120s >/dev/null 2>&1; wait_lag 90 && ok "ingest rolled and caught up" || bad "ingest not caught up after rollout"
echo "  --- R2 helm rollback under load"
R_PREV=$(rev_of $STG_NS $SC_REL); loop_all 90; sleep 8
HELM rollback $SC_REL $S_REV0 -n $STG_NS --wait --timeout 240s >/dev/null 2>&1 && ok "helm rollback scte35-service to rev $S_REV0 (now rev $(rev_of $STG_NS $SC_REL))" || bad "helm rollback failed"
wait_loops 90
[[ "$(KS get deploy scte35-service-api -o jsonpath='{.status.readyReplicas}')" -ge 2 ]] && ok "api has >= 2 ready pods after the rollback" || bad "api pods after rollback"
[[ "$(HELM -n $STG_NS get values $SC_REL -o json | jq -r '.route.enabled')" == false && -z "$(K get httproute -A -o json | jq -r '.items[]|select(.metadata.name|test("scte35"))|.metadata.name')" ]] && ok "route still OFF, no scte35 HTTPRoute" || bad "route present"
wait_lag 90 && ok "caught up after the rollback" || bad "not caught up"
echo "  --- R3 legacy-bridge-scte35 release"
fault_begin bridge-release-ops
kv0=$(drv d_nats.py nats://nats.streaminsight-data.svc:4222 kv SI_LEGACY_BRIDGE scte35); w0=$(jq .value.window_start_ts <<<"$kv0")
B_REV0=$(rev_of $ING_NS $LB_REL)
HELM upgrade $LB_REL "$ROOT/deploy/legacy-bridge" -n $ING_NS --reset-then-reuse-values --set-string podAnnotations.rollout="$(date +%s)" --wait --timeout 180s >/dev/null 2>&1 && ok "bridge helm upgrade (forced rollout) ok (rev $(rev_of $ING_NS $LB_REL))" || bad "bridge helm upgrade failed"
wait_lag 90 && ok "bridge current after the upgrade" || bad "bridge not current"
HELM rollback $LB_REL $B_REV0 -n $ING_NS --wait --timeout 180s >/dev/null 2>&1 && ok "bridge helm rollback to rev $B_REV0 ok" || bad "bridge helm rollback failed"
wait_lag 90 && ok "bridge current after the rollback" || bad "bridge not current after rollback"
HELM -n $ING_NS get values $LB_REL -o yaml > "${TMPDIR:-/tmp}/lb-values.yaml"
HELM uninstall $LB_REL -n $ING_NS --wait >/dev/null 2>&1 && ok "helm uninstall legacy-bridge-scte35" || bad "uninstall failed"
[[ -n "$(drv d_nats.py nats://nats.streaminsight-data.svc:4222 kv SI_LEGACY_BRIDGE scte35 2>/dev/null)" ]] && ok "KV key scte35 survives the uninstall (state kept)" || bad "KV key gone"
sleep 20      # rows keep arriving in legacy while the bridge is gone
HELM install $LB_REL "$ROOT/deploy/legacy-bridge" -n $ING_NS -f "${TMPDIR:-/tmp}/lb-values.yaml" --wait --timeout 180s >/dev/null 2>&1 && ok "helm install from the saved values" || bad "reinstall failed"
rm -f "${TMPDIR:-/tmp}/lb-values.yaml"
wait_lag 90 && ok "bridge and service current after the reinstall" || bad "not current after reinstall"
kv1=$(drv d_nats.py nats://nats.streaminsight-data.svc:4222 kv SI_LEGACY_BRIDGE scte35); w1=$(jq .value.window_start_ts <<<"$kv1")
[[ "$w0" == "$w1" ]] && ok "window_start_ts unchanged after uninstall + reinstall ($w1): no new first start, no backfill" || bad "window_start_ts $w0 -> $w1"
fault_end
sleep 12; wst=$w1; U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
f=$(mktemp); for i in 1 2 3 4; do sqll s_dump.py "$S" "$U" > "$f" 2>/dev/null && jq -e . "$f" >/dev/null 2>&1 && break; sleep 2; done
out=$(K -n "$STG_NS" exec -i si8-drv -- python /work/d_counts.py "$S" "$U" "after release operations" < "$f" 2>&1); rm -f "$f"
PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:\|only'
ab1=$(drv d_tool.py http http://legacy-bridge.streaminsight-ingest.svc.cluster.local/status | jq -c '{window_start_ts,version,last_error}')
[[ "$ab0" == "$ab1" ]] && ok "alarm bridge unaffected (status $ab1)" || bad "alarm bridge status changed: $ab0 -> $ab1"
[[ "$(rev_of $ING_NS legacy-bridge)" == 5 && "$(rev_of $STG_NS alarm-service)" == 13 ]] && ok "alarm releases still legacy-bridge rev 5 / alarm-service rev 13" || bad "alarm release revisions changed"
finish
