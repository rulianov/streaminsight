#!/usr/bin/env bash
# 8.6 / 8.10 alarm-service pod kills on the REAL service: ingest pod delete (SIGTERM) and kill -9, API pod delete and kill -9 under a 5 rps request loop.
# Counts must stay equal to legacy (SQL-L) afterwards; API: graceful delete = 0 non-2xx; a crash may drop in-flight requests (reported, bound API_CRASH_MAX_FAIL, default 3).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
fault_begin pod-kills
wait_lag 90 || bad "not caught up at start"
NATS=nats://nats.streaminsight-data.svc:4222
st0=$(pstats); ls0=$(echo "$st0" | jq .last_seq)
for how in term kill9; do
  t0=$(now)
  if [[ $how == term ]]; then KS delete pod -l app.kubernetes.io/name=alarm-service,app.kubernetes.io/component=ingest --wait=true >/dev/null
  else KS exec deploy/alarm-service-ingest -- sh -c 'kill -9 1' >/dev/null 2>&1; fi
  KS rollout status deploy/alarm-service-ingest --timeout=120s >/dev/null 2>&1; sleep 2
  wait_lag 90 && ok "ingest $how: ready and caught up $(python3 -c "print(round($(now)-$t0))") s later" || bad "ingest $how: not caught up"
  ls=$(pstats | jq .last_seq); python3 -c "import sys; sys.exit(0 if $ls >= $ls0 else 1)" && ok "ingest $how: last_seq in PostgreSQL never moved back ($ls0 -> $ls)" || bad "last_seq moved back"; ls0=$ls
  sleep 15
done
# API pods under load
for how in term kill9; do
  bg_start killload d_load.py --target P --seconds 50 --rps 5 --path-set ui --label "api-$how" --max-fail $([[ $how == term ]] && echo 0 || echo "${API_CRASH_MAX_FAIL:-3}")
  sleep 12
  pod=$(KS get pods -l app.kubernetes.io/name=alarm-service,app.kubernetes.io/component=api -o jsonpath='{.items[0].metadata.name}')
  if [[ $how == term ]]; then KS delete pod "$pod" --wait=false >/dev/null; else KS exec "$pod" -- sh -c 'kill -9 1' >/dev/null 2>&1; fi
  bg_wait killload 120; bg_tally killload
  KS rollout status deploy/alarm-service-api --timeout=120s >/dev/null 2>&1
  [[ "$(KS get deploy alarm-service-api -o jsonpath='{.status.readyReplicas}')" -ge 2 ]] && ok "api $how: back to >= 2 ready pods" || bad "api $how: not back to 2 ready"
  sleep 5
done
# PDB (minAvailable 1) through the Eviction API: with exactly 2 ready API pods the first eviction is allowed, an immediate second one must be refused (429)
for ((i=0; i<60; i++)); do [[ "$(KS get deploy alarm-service-api -o jsonpath='{.status.readyReplicas}')" == 2 && "$(KS get hpa alarm-service-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && break; sleep 5; done
if [[ "$(KS get deploy alarm-service-api -o jsonpath='{.status.readyReplicas}')" == 2 ]]; then
  evict() { printf '{"apiVersion":"policy/v1","kind":"Eviction","metadata":{"name":"%s","namespace":"%s"}}' "$1" "$STG_NS" | K create --raw "/api/v1/namespaces/$STG_NS/pods/$1/eviction" -f - 2>&1 | tr '\n' ' ' | cut -c1-200; }
  pa=$(KS get pods -l app.kubernetes.io/name=alarm-service,app.kubernetes.io/component=api -o jsonpath='{.items[0].metadata.name}'); pb=$(KS get pods -l app.kubernetes.io/name=alarm-service,app.kubernetes.io/component=api -o jsonpath='{.items[1].metadata.name}')
  r1=$(evict "$pa"); r2=$(evict "$pb")
  echo "  eviction 1: $r1"; echo "  eviction 2: $r2"
  echo "$r1" | grep -q '"status": *"Success"\|Success' && ok "PDB: first eviction allowed" || bad "PDB: first eviction not allowed ($r1)"
  echo "$r2" | grep -qi 'disruption budget\|429\|TooManyRequests' && ok "PDB: second eviction refused while only one pod is available" || bad "PDB: second eviction not refused ($r2)"
  KS rollout status deploy/alarm-service-api --timeout=120s >/dev/null 2>&1
else echo "  (PDB eviction test skipped: HPA not at 2 replicas)"; fi
[[ "$(KS get pdb alarm-service-api -o jsonpath='{.status.currentHealthy}')" -ge 1 ]] && ok "PDB alarm-service-api healthy >= minAvailable" || bad "PDB"
wait_lag 60 >/dev/null; b=$(bstatus); wst=$(echo "$b" | jq .window_start_ts); sleep 11; U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
counts_check "$S" "$U" "after the pod kills"
finish
