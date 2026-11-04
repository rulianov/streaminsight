#!/usr/bin/env bash
# 6.7 HPA (2..4, CPU 300% of 200m): a bounded list load (default 150 s, 24 threads, through the gateway Service) must scale the Deployment up; then wait for the
# scale-down (stabilisation 600 s; WAIT_DOWN_S default 900, SKIP_HPA_DOWN=1 only records). Also: requests/limits as designed, PDB, no restarts.
source "$(dirname "$0")/common.sh"
tools_start || exit 1; media_ensure || exit 1
SECS=${LOAD_S:-150}; TH=${THREADS:-24}
hpa() { KI get hpa media-catalog-api -o jsonpath='{.status.currentReplicas}/{.status.desiredReplicas} cpu={.status.currentMetrics[0].resource.current.averageUtilization}%'; }
echo "  before: $(hpa)"; r0=$(KI get deploy media-catalog-api -o jsonpath='{.status.readyReplicas}')
SAMP=$(mktemp); SAMPLER_PID=$(cat_sampler "$SAMP" 3); trap 'kill $SAMPLER_PID 2>/dev/null; rm -f $SAMP' EXIT
( for i in $(seq $((SECS/10+8))); do sleep 10; echo "  [$((i*10))s] hpa $(hpa) pods=$(KI get pods -l "$SEL_CAT" --no-headers | grep -c Running)"; done ) &
MON=$!
absorb < <(T hpaload.py "$GSVC" "$SECS" "$TH")
wait $MON 2>/dev/null
mx=$(KI get hpa media-catalog-api -o jsonpath='{.status.desiredReplicas}'); echo "  after the load: $(hpa)"
kill $SAMPLER_PID 2>/dev/null; cat_peaks "$SAMP" | sed 's/^/  /'
peak_pods=$(awk '{print $2}' "$SAMP" | sort -u | wc -l | tr -d ' '); echo "  distinct catalog pods seen during the load: $peak_pods"
(( peak_pods > r0 )) && ok "HPA scaled up under load ($r0 -> $peak_pods pods seen)" || bad "no scale-up ($r0 pods, peak $peak_pods): $(hpa)"
KI get hpa media-catalog-api -o jsonpath='{.spec.minReplicas}-{.spec.maxReplicas} metric={.spec.metrics[0].resource.target.averageUtilization}% scaleDown={.spec.behavior.scaleDown.stabilizationWindowSeconds}s{"\n"}' | sed 's/^/  HPA spec: /'
if [[ -z "${SKIP_HPA_DOWN:-}" ]]; then
  t0=$(date +%s); echo "  waiting for the scale-down (up to ${WAIT_DOWN_S:-900} s)"
  while :; do n=$(KI get deploy media-catalog-api -o jsonpath='{.status.replicas}'); [[ "$n" == 2 ]] && break; (( $(date +%s)-t0 > ${WAIT_DOWN_S:-900} )) && break; sleep 15; done
  [[ "$n" == 2 ]] && ok "scaled back down to 2 after $(( $(date +%s)-t0 )) s" || bad "still $n replicas after ${WAIT_DOWN_S:-900} s"
fi
res=$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].resources}'); echo "  resources: $res"
echo "$res" | jq -e '.requests.cpu=="200m" and .requests.memory=="256Mi" and .limits.memory=="1Gi" and (.limits.cpu==null)' >/dev/null && ok "requests 200m/256Mi, memory limit 1Gi, no CPU limit" || bad "resources differ"
KI get pdb media-catalog-api -o jsonpath='{.spec.minAvailable}' | grep -q 1 && ok "PDB minAvailable 1" || bad "PDB"
KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.terminationGracePeriodSeconds} {.spec.template.spec.containers[0].lifecycle.preStop.exec.command}' | sed 's/^/  grace + preStop: /'
echo "  restarts: $(KI get pods -l "$SEL_CAT" -o jsonpath='{range .items[*]}{.metadata.name}={.status.containerStatuses[0].restartCount}({.status.containerStatuses[0].lastState.terminated.reason}) {end}')"
finish
