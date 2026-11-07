#!/usr/bin/env bash
# G15 HPA / PDB: under load (24 h /series from many workers) the api scales from 2 to more pods and back; the PDB refuses the eviction of the second pod while only one is allowed to go.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
sid=$(sqllr s_export.py streams | jq -r '.[0]')
n0=$(KS get deploy metrics-service-api -o jsonpath='{.status.readyReplicas}'); echo "  api replicas before: $n0"
bg_start burst d_load.py burst metrics-service-api.streaminsight-staging.svc.cluster.local:80 "/api/streams/$sid/series?seconds=86400" 24 420
mx=$n0; for i in $(seq 1 24); do sleep 20; n=$(KS get deploy metrics-service-api -o jsonpath='{.status.readyReplicas}'); [[ "${n:-0}" -gt "$mx" ]] && mx=$n; done
[[ "$mx" -gt "$n0" ]] && ok "HPA scaled the api from $n0 to $mx under load" || bad "no scale-up under load (max $mx)"
bg_wait burst 120; bg_out burst | tail -1 | sed 's/^/  load: /'
for i in $(seq 1 40); do n=$(KS get deploy metrics-service-api -o jsonpath='{.status.replicas}'); [[ "$n" == "$n0" ]] && break; sleep 20; done
[[ "$n" == "$n0" ]] && ok "scaled back to $n0 after the load" || echo "  note: still $n replicas (HPA scale-down stabilisation is 5 min)"
# PDB: minAvailable 1 with 2 pods allows one eviction; after the first the second must be refused (429)
# select by name AND component: component=api alone also matches alarm-, scte35- and source-registry-api (the first run evicted an alarm-service-api pod)
pods=($(KS get pods -l app.kubernetes.io/name=metrics-service,app.kubernetes.io/component=api -o name | sed 's|pod/||'))
evict() { KS create --raw "/api/v1/namespaces/$STG_NS/pods/$1/eviction" -f <(echo "{\"apiVersion\":\"policy/v1\",\"kind\":\"Eviction\",\"metadata\":{\"name\":\"$1\",\"namespace\":\"$STG_NS\"}}") 2>&1 | tr -d '\n'; }
if [[ ${#pods[@]} -ge 2 ]]; then
  r1=$(evict ${pods[0]}); r2=$(evict ${pods[1]})
  echo "  first eviction: ${r1:0:120}"; echo "  second eviction: ${r2:0:160}"
  grep -qi 'cannot evict\|TooManyRequests\|disruption budget' <<<"$r2" && ok "PDB refused the second eviction" || bad "second eviction was not refused"
  KS rollout status deploy/metrics-service-api --timeout=120s >/dev/null
fi
finish
