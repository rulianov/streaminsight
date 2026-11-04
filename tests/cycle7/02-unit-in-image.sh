#!/usr/bin/env bash
# 8.2 unit tests inside the BUILT images (one-shot pods): legacy-bridge (no database) and alarm-service (PostgreSQL tests on a throwaway schema).
source "$(dirname "$0")/common.sh"
run() { # name image cmd...
  local n="$1" img="$2"; shift 2
  K -n "$STG_NS" delete pod "$n" --ignore-not-found --wait=true >/dev/null 2>&1
  K -n "$STG_NS" run "$n" --image="$img" --restart=Never --rm -i --quiet --labels=app.kubernetes.io/name=si7-tools --overrides="{\"spec\":{\"automountServiceAccountToken\":false,\"securityContext\":{\"runAsUser\":10001,\"runAsNonRoot\":true,\"seccompProfile\":{\"type\":\"RuntimeDefault\"}},\"containers\":[{\"name\":\"$n\",\"image\":\"$img\",\"stdin\":true,\"command\":[\"sh\",\"-c\"],\"args\":[\"$*\"],\"env\":[{\"name\":\"AL_TEST_DB_URL\",\"valueFrom\":{\"secretKeyRef\":{\"name\":\"alarm-service-db\",\"key\":\"uri\"}}}],\"securityContext\":{\"allowPrivilegeEscalation\":false,\"capabilities\":{\"drop\":[\"ALL\"]}}}]}}" 2>&1
}
out=$(run si7-ut-lb "$(lb_image)" "cd /opt/legacy-bridge && python -m unittest discover -s tests -t . 2>&1 | tail -6")
echo "$out" | sed 's/^/  /' | tail -5
echo "$out" | grep -q '^OK' && ok "legacy-bridge unit tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "legacy-bridge unit tests"
# PostgreSQL tests create and drop their own test_* schemas in the alarms database (the `alarms` role owns the database); they never touch public
out=$(run si7-ut-al "$(al_image)" "cd /opt/alarm-service && python -m unittest discover -s tests -t . 2>&1 | tail -8")
echo "$out" | sed 's/^/  /' | tail -6
echo "$out" | grep -q '^OK' && ok "alarm-service unit tests in the image: $(echo "$out" | grep -o 'Ran [0-9]* tests')" || bad "alarm-service unit tests"
echo "$out" | grep -q 'skipped' && bad "PostgreSQL tests were skipped" || ok "no skipped tests (PostgreSQL tests ran, including test_handlers_match_legacy)"
n=$(drv d_tool.py http http://127.0.0.1:1 2>/dev/null; sqll d_tool.py bstatus >/dev/null 2>&1; echo)
c=$(retry K -n "$STG_NS" exec si7-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['AL_DB_URL']) as c: print(c.execute(\"select count(*) from information_schema.schemata where schema_name like 'test\\_%'\").fetchone()[0])")
[[ "$c" == 0 ]] && ok "no test_* schemas left behind in the alarms database" || bad "leftover test schemas: $c"
finish
