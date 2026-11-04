#!/usr/bin/env bash
# 8.2 unit tests inside the BUILT images (one-shot pods): legacy-bridge (no database) and alarm-service (PostgreSQL tests on a throwaway schema).
source "$(dirname "$0")/common.sh"
run() { # name image shell-command : one-shot pod, logs returned after completion
  local n="$1" img="$2" cmd="$3" i ph
  K -n "$STG_NS" delete pod "$n" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | K -n "$STG_NS" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $n, labels: { app.kubernetes.io/name: si7-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $img
      command: ["sh", "-c"]
      args: ["$cmd"]
      env: [ { name: AL_TEST_DB_URL, valueFrom: { secretKeyRef: { name: alarm-service-db, key: uri } } } ]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
YAML
  for ((i=0; i<150; i++)); do ph=$(K -n "$STG_NS" get pod "$n" -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 2; done
  K -n "$STG_NS" logs "$n" 2>&1; K -n "$STG_NS" delete pod "$n" --wait=false >/dev/null 2>&1
}
out=$(run si7-ut-lb "$(lb_image)" "cd /opt/legacy-bridge && python -m unittest discover -s tests -t . 2>&1 | tail -6")
echo "$out" | sed 's/^/  /' | tail -5
echo "$out" | grep -q '^OK' && ok "legacy-bridge unit tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "legacy-bridge unit tests"
# PostgreSQL tests create and drop their own test_* schemas in the alarms database (the `alarms` role owns the database); they never touch public
out=$(run si7-ut-al "$(al_image)" "cd /opt/alarm-service && python -m unittest discover -s tests -t . 2>&1 | tail -8")
echo "$out" | sed 's/^/  /' | tail -6
echo "$out" | grep -q '^OK' && ok "alarm-service unit tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "alarm-service unit tests"
echo "$out" | grep -q 'skipped' && bad "PostgreSQL tests were skipped" || ok "no skipped tests (PostgreSQL tests ran, including test_handlers_match_legacy)"
c=$(retry K -n "$STG_NS" exec si7-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['AL_DB_URL']) as c: print(c.execute(\"select count(*) from information_schema.schemata where schema_name ~ '^test_'\").fetchone()[0])")
[[ "$c" == 0 ]] && ok "no test_* schemas left behind in the alarms database" || bad "leftover test schemas: $c"
finish
