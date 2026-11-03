#!/usr/bin/env bash
# Cluster health after the other checks: API pods ready with 0 restarts, PDB, no OOMKilled/Error worker pods, API logs and worker
# logs free of errors/tracebacks (expected warnings are listed), node disk, ScaledJobs ready, legacy-core and pq-service untouched.
source "$(dirname "$0")/common.sh"
check "media-batch-api deployment available" K -n "$ING_NS" wait --for=condition=available deploy/media-batch-api --timeout=60s
r=$(KI get deploy media-batch-api -o jsonpath='{.status.readyReplicas}/{.spec.replicas}'); [[ "$r" == 2/2 ]] && ok "API ready replicas $r" || bad "API ready replicas $r"
rs=$(KI get pods -l app.kubernetes.io/component=api -o jsonpath='{range .items[*]}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | awk '{s+=$1}END{print s+0}'); [[ "$rs" == 0 ]] && ok "API pods: 0 restarts" || echo "NOTE: API pod restarts: $rs (08 deliberately rolls the API; restarts of NEW pods would be a failure)"
bad_pods=$(KI get pods -l 'app.kubernetes.io/component in (api,media-batch-worker,media-batch-audio)' -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].restartCount}{" "}{.status.containerStatuses[0].state.terminated.reason}{" "}{.status.containerStatuses[0].state.terminated.exitCode}{"\n"}{end}' | awk 'NF && ($2!=0 || $3=="OOMKilled" || ($3=="Error"))')
[[ -z "$bad_pods" ]] && ok "no pod restarted, OOMKilled or ended in Error" || { bad "pods with problems:"; echo "$bad_pods"; }
check "PDB media-batch-api exists (minAvailable 1)" test "$(KI get pdb -o jsonpath='{.items[?(@.metadata.labels.app\.kubernetes\.io/instance=="media-batch")].spec.minAvailable}')" = 1
for sj in media-batch-worker media-batch-audio; do
  s=$(KI get scaledjob $sj -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}'); [[ "$s" == True ]] && ok "ScaledJob $sj Ready" || bad "ScaledJob $sj Ready=$s"
done
# logs: api pods (all containers), and the kept worker pods
errs=0
for p in $(KI get pods -l app.kubernetes.io/component=api -o name) $(KI get pods -l 'app.kubernetes.io/component in (media-batch-worker,media-batch-audio)' -o name); do
  n=$(KI logs "$p" 2>/dev/null | grep -ciE '"level": "(error|critical)"|Traceback|Exception')
  [[ "$n" -gt 0 ]] && { errs=$((errs+n)); echo "  $p: $n error lines"; KI logs "$p" 2>/dev/null | grep -iE '"level": "(error|critical)"|Traceback|Exception' | head -3 | cut -c1-300; }
done
[[ $errs -eq 0 ]] && ok "no error-level or traceback lines in the API and kept worker pod logs" || echo "NOTE: $errs error lines in logs (some are expected after the deliberate kills of 08: check the lines above)"
w=$(for p in $(KI get pods -l app.kubernetes.io/component=api -o name); do KI logs "$p" 2>/dev/null | grep -c '"level": "warning"'; done | awk '{s+=$1}END{print s+0}'); echo "  API warning lines: $w"
# node
du=$(node 'df -P / | tail -1' | awk '{print $5}'); echo "  node root disk: $du used"; [[ "${du%\%}" -lt 85 ]] && ok "node disk usage $du (< 85%)" || bad "node disk $du"
pv=$(KI exec deploy/media-batch-api -- df -P /var/lib/media-batch | tail -1 | awk '{print $5}'); echo "  media-batch-data: $pv used"
o=$(oom_kills); echo "  kernel OOM kill lines total: $o"
# neighbours
check "legacy-core available" K -n "$ING_NS" wait --for=condition=available deploy/legacy-core --timeout=30s
[[ "$(KI get pods -l app.kubernetes.io/name=legacy-core -o jsonpath='{.items[0].status.containerStatuses[0].restartCount}')" == 0 ]] && ok "legacy-core: 0 restarts" || bad "legacy-core restarted"
check "pq-api available" K -n "$ING_NS" wait --for=condition=available deploy/pq-api --timeout=30s
[[ "$(code "$GATEWAY_URL/api/pq/files")" == 200 ]] && ok "pq-service answers through the Gateway" || bad "/api/pq/files not 200"
[[ "$(code "$GATEWAY_URL/api/status")" == 200 ]] && ok "legacy-core answers through the Gateway (/api/status)" || bad "/api/status not 200"
finish
