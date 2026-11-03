#!/usr/bin/env bash
# 6.2 Unit tests inside the DEPLOYED image, in one-shot pods (never in a live API pod: cycle 2 finding):
#  (1) the baseline media tests of test_features.py, unchanged;
#  (2) the media_inspector tests against a throwaway schema of the real `mediainspector` database (store contract included, no skips),
#      python as PID 1 (as in a worker pod, no reaper), incl. test_proxy_key_matches_legacy, affinity stability, hop loop guard.
source "$(dirname "$0")/common.sh"
img=$(img_of); POD=ct5-unit-tests-$$
trap 'KI delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1' EXIT
run_in_pod() { # $1 = shell command, $2 = lines of output to show
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  local cmd; cmd=$(jq -Rn --arg c "$1" '$c')
  cat <<YAML | KI apply -f - >/dev/null || return 99
apiVersion: v1
kind: Pod
metadata: { name: $POD, labels: { app.kubernetes.io/name: ct5-unit-tests } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $img
      command: ["sh", "-c", $cmd]
      env:
        - { name: CAT_TEST_DB_URL, valueFrom: { secretKeyRef: { name: media-catalog-db, key: uri } } }
        - { name: PYTHONWARNINGS, value: ignore }
        - { name: TMPDIR, value: /tmp }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, appArmorProfile: { type: Unconfined } }
      resources: { requests: { cpu: 500m, memory: 1Gi }, limits: { memory: 4Gi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp }, { name: legacy, mountPath: /var/lib/streamscope, readOnly: true } ]
  volumes: [ { name: tmp, emptyDir: {} }, { name: legacy, persistentVolumeClaim: { claimName: si-media, readOnly: true } } ]
YAML
  local i ph=""
  for ((i=0; i<450; i++)); do ph=$(KI get pod "$POD" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 2; done
  KI logs "$POD" 2>&1 | grep -v 'ResourceWarning\|tracemalloc' | tail -"${2:-6}"
  local rc; rc=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}' 2>/dev/null)
  KI delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1
  [[ "$ph" == Succeeded && "${rc:-1}" == "0" ]]
}
run_in_pod 'cd /opt/media-catalog/baseline/tests && python -m unittest test_features 2>&1' 8 \
  && ok "baseline test_features.py (capture/media tests) passes unchanged" || bad "baseline tests failed"
out=$(run_in_pod 'cd /opt/media-catalog && exec python -m unittest discover -s tests -t . -v 2>&1' 600); rc=$?
echo "$out" | tail -6
n=$(echo "$out" | grep -c ' \.\.\. ok$'); echo "  tests ok: $n"
[[ $rc -eq 0 ]] && ok "media_catalog unit tests pass in the image ($n ok)" || { bad "media_catalog unit tests failed"; echo "$out" | grep -E 'FAIL|ERROR' | head; }
echo "$out" | grep -qi 'skipped' && bad "some tests were skipped" || ok "no skipped tests (PostgreSQL contract ran on a real database)"
for t in test_list_equals_legacy test_upload_success_and_meta test_meta_sql_semantics_empty_source_keeps_the_old_one test_ranges_are_byte_equal test_path_validation test_2000_entry_cutoff_branch test_error_statuses test_tus_resumable_is_required_except_options_and_info test_lease_gives_423_and_a_dead_lease_is_taken_over test_offset_comes_from_fstat_not_from_the_database test_expired_upload_gives_410_and_its_part_is_gone; do
  echo "$out" | grep -q "$t.* ok$" && ok "ran: $t (pins reuse of the baseline)" || bad "did not run/pass: $t"
done
# throwaway schemas of the run
left=$(KI exec deploy/media-catalog-api -c media-catalog-api -- python -c "
import os,psycopg
with psycopg.connect(os.environ['CAT_DB_URL'],autocommit=True) as c:
    print(c.execute(\"SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'test_%'\").fetchone()[0])" 2>/dev/null)
[[ "$left" == 0 ]] && ok "no throwaway test_* schemas left" || bad "$left test schemas left"
finish
