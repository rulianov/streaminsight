#!/usr/bin/env bash
# 7.2 Unit tests inside the deployed image, in one-shot pods (NOT in a live API pod: cycle 2 finding). uid 10001, Unconfined (as a
# worker), a throwaway schema (test_*) of the real `analysis` database via TA_TEST_DB_URL (dropped at the end):
#  (1) the baseline tests/test_analyzer.py and test_codecs.py, unchanged;
#  (2) the service tests (test_handlers_match_legacy, test_report_bytes in test_api/test_identity, first id >= base, worker, outbox,
#      store contract on PostgreSQL), with no skipped test.
source "$(dirname "$0")/common.sh"
img=$(img_of); POD=ta6-unit-tests-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1; cleanup' EXIT
run_in_pod() { # $1 = shell command, $2 = lines of output to show
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  local cmd; cmd=$(jq -Rn --arg c "$1" '$c')
  cat <<YAML | KI apply -f - >/dev/null || return 99
apiVersion: v1
kind: Pod
metadata: { name: $POD, labels: { app.kubernetes.io/name: ta6-unit-tests } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $img
      command: ["sh", "-c", $cmd]
      env:
        - { name: TA_TEST_DB_URL, valueFrom: { secretKeyRef: { name: ts-analysis-db, key: uri } } }
        - { name: PYTHONWARNINGS, value: ignore }
        - { name: TMPDIR, value: /tmp }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, appArmorProfile: { type: Unconfined } }
      resources: { requests: { cpu: 500m, memory: 1Gi }, limits: { memory: 4Gi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp }, { name: legacy, mountPath: /var/lib/streamscope, readOnly: true } ]
  volumes: [ { name: tmp, emptyDir: {} }, { name: legacy, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } } ]
YAML
  local i ph=""
  for ((i=0; i<600; i++)); do
    ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null)
    [[ "$ph" == "Succeeded" || "$ph" == "Failed" ]] && break; sleep 2
  done
  KI logs "$POD" 2>&1 | grep -v 'ResourceWarning\|tracemalloc' | tail -${2:-8}
  local rc; rc=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}' 2>/dev/null)
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  [[ "$ph" == "Succeeded" && "${rc:-1}" == "0" ]]
}
out=$(run_in_pod 'cd /opt/ts-analysis/baseline/tests && python -m unittest test_analyzer test_codecs 2>&1 | tail -5' 8); rc=$?; echo "$out"
echo "$out" | grep -q '^OK' && ok "baseline test_analyzer.py + test_codecs.py pass unchanged" || bad "baseline tests failed"
out=$(run_in_pod 'cd /opt/ts-analysis && python -m unittest discover -s tests -t . -v 2>&1' 400); rc=$?
echo "$out" | grep -E 'FAIL|ERROR|^Ran|^OK|skipped' | head -20
n=$(echo "$out" | grep -E '^Ran ' | awk '{print $2}')
[[ $rc -eq 0 ]] && echo "$out" | grep -q '^OK' && ok "service unit tests pass ($n tests) on PostgreSQL (throwaway schemas)" || bad "service unit tests failed (rc $rc)"
echo "$out" | grep -qi 'skipped' && bad "some tests were skipped (PostgreSQL not used?)" || ok "no skipped tests"
n=$(echo "$out" | grep "tests.test_handlers_match_legacy" | grep -c " ok$"); (( n >= 15 )) && ok "test_handlers_match_legacy module: $n tests passed" || bad "test_handlers_match_legacy: only $n passed"
for t in test_detail_is_byte_equal_with_key_order test_report_is_text_not_jsonb test_legacy_report_text_is_plain_json_dumps test_success_stores_exact_text_and_events; do
  c=$(echo "$out" | grep -A1 "^$t " | grep -c " ok$"); [[ "$c" -ge 1 ]] && ok "$t ran and passed ($c variants)" || bad "$t not found as passed in the run"
done
echo "$out" | grep -E 'test_.*(first|base|identity).* ok$' | head -4 | cut -c1-140
echo "$out" | grep -E 'test_.*(first|base|identity).* ok$' | grep -q . && ok "first-id-at-least-base test passed" || bad "no first-id/base test found in the run"
# drop the throwaway schemas of the run
for s in $(db_sql "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'"); do db_sql "DROP SCHEMA \"$s\" CASCADE" >/dev/null; done
left=$(db_sql "SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'"); [[ "$left" == 0 ]] && ok "throwaway test schemas dropped" || bad "$left test schemas left"
finish
