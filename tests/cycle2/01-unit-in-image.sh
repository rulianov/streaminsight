#!/usr/bin/env bash
# Unit tests inside the deployed image: the baseline PQ tests (unchanged, need ffmpeg) and the pq_service tests
# (store contract + API + worker run against a throwaway schema of the real `pq` database).
# They run in a one-shot test pod (worker-like resources and security context), NOT inside a live pq-api pod: the
# baseline media tests run ffmpeg/libvmaf and exceed pq-api's 1Gi memory limit (OOM-kill of the API container).
source "$(dirname "$0")/common.sh"
check "pq-api deployment is available" K -n "$ING_NS" wait --for=condition=available deploy/pq-api --timeout=60s
img=$(KI get deploy pq-api -o jsonpath='{.spec.template.spec.containers[0].image}')
secret=$(KI get deploy pq-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="PQ_DB_URL")].valueFrom.secretKeyRef.name}')
skey=$(KI get deploy pq-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="PQ_DB_URL")].valueFrom.secretKeyRef.key}')
POD=pq-unit-tests-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
run_in_pod() { # $1 = shell command; prints its output (last lines), returns its exit code
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  local cmd; cmd=$(jq -Rn --arg c "$1" '$c')     # JSON string = valid YAML flow scalar, quotes survive
  cat <<YAML | KI apply -f - >/dev/null || return 99
apiVersion: v1
kind: Pod
metadata: { name: $POD, labels: { app.kubernetes.io/name: pq-unit-tests } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $img
      command: ["sh", "-c", $cmd]
      env:
        - { name: PQ_DB_URL, valueFrom: { secretKeyRef: { name: $secret, key: $skey } } }
        - { name: PYTHONWARNINGS, value: ignore }
        - { name: TMPDIR, value: /tmp }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, appArmorProfile: { type: Unconfined } }
      resources: { requests: { cpu: 500m, memory: 1Gi }, limits: { memory: 5Gi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: tmp, emptyDir: {} } ]
YAML
  local i ph=""
  for ((i=0; i<600; i++)); do
    ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null)
    [[ "$ph" == "Succeeded" || "$ph" == "Failed" ]] && break; sleep 2
  done
  KI logs "$POD" 2>&1 | grep -v 'ResourceWarning\|fingerprints(\|tracemalloc' | tail -${2:-6}
  local rc; rc=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}' 2>/dev/null)
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  [[ "$ph" == "Succeeded" && "${rc:-1}" == "0" ]]
}
run_in_pod 'python -m unittest discover -s /opt/pq-service/baseline/tests -p test_pq.py 2>&1' 6 \
  && ok "baseline tests/test_pq.py pass unchanged (in test pod)" || bad "baseline PQ tests failed"
out=$(run_in_pod 'cd /opt/pq-service && PQ_TEST_DB_URL="$PQ_DB_URL" python -m unittest discover -s tests -t . 2>&1' 6); rc=$?
echo "$out"
[[ $rc -eq 0 ]] && ok "pq_service unit tests pass (memory fake + real PostgreSQL)" || bad "pq_service unit tests failed"
echo "$out" | grep -q 'skipped' && bad "some pq_service tests were skipped (PostgreSQL not used)" || ok "no skipped tests"
# No leftover test schemas.
n=$(db_sql "SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'")
[[ "$n" == "0" ]] && ok "no leftover test_* schemas" || bad "$n leftover test_* schemas in database pq"
finish
