#!/usr/bin/env bash
# Removes the cycle 9 scratch objects and the tools pods. KEEPS the soak (CronJob cycle9-soak, ConfigMaps cycle9-soak-*, ServiceAccount/Role/RoleBinding si9-soak) unless CLEAN_SOAK=1.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
KS get pod si9-drv >/dev/null 2>&1 && scr_down && ok "scratch objects and schema msscratch removed" || KS delete pod,svc,pvc,cm,networkpolicy -l app.kubernetes.io/name=$SCR --ignore-not-found >/dev/null 2>&1
KS exec si9-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['MS_DB_URL'], autocommit=True) as c: c.execute('DROP SCHEMA IF EXISTS msspike CASCADE')" >/dev/null 2>&1
KS delete pod si9-drv --ignore-not-found >/dev/null 2>&1; KI delete pod si9-sqll --ignore-not-found >/dev/null 2>&1
if [[ "${CLEAN_SOAK:-0}" == 1 ]]; then KS delete cronjob,cm,sa,role,rolebinding -l app.kubernetes.io/name=si9-soak --ignore-not-found >/dev/null 2>&1; echo "  soak objects removed"; else echo "  soak kept (CronJob cycle9-soak, ConfigMap cycle9-soak-results)"; fi
ok "cleanup done"
finish
