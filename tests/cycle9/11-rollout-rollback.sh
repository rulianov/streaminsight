#!/usr/bin/env bash
# G14 Rollout / rollback: a 5 rps loop through the probe-gateway Service (only if its historyUrl already points here; otherwise skipped) and through the metrics Service; helm upgrade (annotation bump), rollout
# restart of api and writer, then `helm rollback` to the previous revision: 0 non-2xx, 0 lost rows (legacy key sets compared at the end).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
rev0=$(rev_of $STG_NS $MS_REL); echo "  revision before: $rev0"
b=$(bstatus); wst=$(jq '[.tables[].window_start_ts]|max' <<<"$b")
fault_begin rollout
bg_start loopP d_load.py rps metrics-service-api.streaminsight-staging.svc.cluster.local:80 "/api/streams/$(sqllr s_export.py streams | jq -r '.[0]')/series?seconds=900" 5 240
hu=$(HELM -n $STG_NS get values probe-gateway -a -o json 2>/dev/null | jq -r '.config.historyUrl // ""')
[[ "$hu" == *metrics-service* ]] && bg_start loopG d_load.py rps probe-gateway.streaminsight-staging.svc.cluster.local:80 "/api/streams/$(sqllr s_export.py streams | jq -r '.[0]')/series?seconds=900" 5 240
sleep 10
HELM -n $STG_NS upgrade $MS_REL "$ROOT/deploy/metrics-service" --reuse-values --set-string podAnnotations.rollout="$(date +%s)" --wait --timeout 300s >/dev/null && ok "helm upgrade (api + writer rolling update)" || bad "helm upgrade"
KS rollout restart deploy/metrics-service-api >/dev/null; KS rollout status deploy/metrics-service-api --timeout=240s >/dev/null && ok "api rollout restart complete" || bad "api rollout"
KS rollout restart deploy/metrics-service-writer >/dev/null; KS rollout status deploy/metrics-service-writer --timeout=240s >/dev/null && ok "writer rollout restart complete (two writers serialised by FOR UPDATE)" || bad "writer rollout"
HELM -n $STG_NS rollback $MS_REL "$rev0" --wait --timeout 300s >/dev/null && ok "helm rollback to revision $rev0" || bad "helm rollback"
bg_wait loopP 300 || bad "loop did not finish"
out=$(bg_out loopP | tail -1); echo "  loop P: $out"
echo "$out" | grep -q "'codes': {200: [0-9]*}" && ok "metrics Service: 0 non-2xx during upgrade, restarts and rollback" || bad "non-2xx during the rollout: $out"
if [[ "$hu" == *metrics-service* ]]; then bg_wait loopG 60; out=$(bg_out loopG | tail -1); echo "  loop G: $out"; echo "$out" | grep -q "'codes': {200: [0-9]*}" && ok "probe-gateway path: 0 non-2xx" || bad "probe-gateway path non-2xx"; fi
wait_lag 120 && ok "writer caught up after the rollout" || bad "not caught up"
sleep 20; since=$(python3 -c "print($wst+1)"); until=$(python3 -c "print($(now)-40)")
sqll s_export.py keys "$since" "$until" > /tmp/c9-r.json; out=$(KS exec -i si9-drv -- python /work/d_counts.py "$since" "$until" "after rollout" < /tmp/c9-r.json 2>&1); rm -f /tmp/c9-r.json
PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
finish
