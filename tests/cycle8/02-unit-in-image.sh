#!/usr/bin/env bash
# 10.2 unit tests inside the BUILT images (one-shot pods): legacy-bridge 1.1.0 (no database), scte35-service 1.0.0 (PostgreSQL tests on throwaway test_* schemas of database scte35, including
# test_handlers_match_legacy against the baseline streamscope) and the ts-analysis (fix release) purge fan-out tests (throwaway test_* schemas of the ts-analysis database).
source "$(dirname "$0")/common.sh"
run() { # name namespace image shell-command envspec(json array)
  local n="$1" ns="$2" img="$3" cmd="$4" env="${5:-[]}" i ph
  K -n "$ns" delete pod "$n" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | K -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $n, labels: { app.kubernetes.io/name: si8-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $img
      command: ["sh", "-c"]
      args: ["$cmd"]
      env: $env
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
YAML
  for ((i=0; i<240; i++)); do ph=$(K -n "$ns" get pod "$n" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 2; done
  K -n "$ns" logs "$n" 2>&1; K -n "$ns" delete pod "$n" --wait=false >/dev/null 2>&1
}
out=$(run si8-ut-lb $ING_NS "$(lb_image)" "cd /opt/legacy-bridge && python -m unittest discover -s tests -t . 2>&1 | tail -6")
echo "$out" | sed 's/^/  /' | tail -5
echo "$out" | grep -q '^OK' && ok "legacy-bridge unit tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "legacy-bridge unit tests"
out=$(run si8-ut-sc $STG_NS "$(sc_image)" "cd /opt/scte35-service && python -m unittest discover -s tests -t . -v 2>&1 | grep -E 'skipped|^Ran|^OK|parity|FAIL|ERROR'" '[ { name: SC_TEST_DB_URL, valueFrom: { secretKeyRef: { name: scte35-service-db, key: uri } } } ]')
echo "$out" | sed 's/^/  /' | tail -6
echo "$out" | grep -q '^OK' && ok "scte35-service unit tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "scte35-service unit tests"
echo "$out" | grep -q "skipped 'SC_TEST_DB_URL" && bad "PostgreSQL tests were skipped" || ok "no PostgreSQL test skipped (the one skip is the PyYAML contract test: PyYAML is not in the image); test_handlers_match_legacy ran"
out=$(run si8-ut-ta $ING_NS "$(ta_image)" "cd /opt/ts-analysis && python -m unittest discover -s tests -t . -k OwnerFanout -k never_reused -k raises_an_empty -k event_key -k created_ms 2>&1 | tail -6" '[ { name: TA_TEST_DB_URL, valueFrom: { secretKeyRef: { name: ts-analysis-db, key: uri } } } ]')
echo "$out" | sed 's/^/  /' | tail -5
echo "$out" | grep -q '^OK' && ok "ts-analysis (fix release) purge fan-out tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "ts-analysis fan-out tests"
tools_up >/dev/null 2>&1
c=$(retry K -n "$STG_NS" exec si8-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['SC_DB_URL']) as c: print(c.execute(\"select count(*) from information_schema.schemata where schema_name ~ '^test_'\").fetchone()[0])")
[[ "$c" == 0 ]] && ok "no test_* schemas left behind in the scte35 database" || bad "leftover test schemas: $c"
finish
