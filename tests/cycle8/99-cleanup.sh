#!/usr/bin/env bash
# Removes the cycle 8 scratch objects and the tools pods. KEEPS the soak (CronJob cycle8-soak, ConfigMaps cycle8-soak-*, ServiceAccount/Role/RoleBinding si8-soak) unless CLEAN_SOAK=1.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
KS get pod si8-drv >/dev/null 2>&1 && scr_down && ok "scratch objects and schema scscratch removed" || KS delete pod,svc,pvc,cm,networkpolicy -l app.kubernetes.io/name=$SCR --ignore-not-found >/dev/null 2>&1
KI delete pod,svc,cm -l app.kubernetes.io/name=$SCR --ignore-not-found --wait=true >/dev/null 2>&1
# scratch ts-analysis schema
KS exec si8-drv -- python -c "print(1)" >/dev/null 2>&1
if [[ -n "$(KS get secret ts-analysis-db -o name 2>/dev/null)" ]]; then :; fi
KI get secret ts-analysis-db >/dev/null 2>&1 && KI delete pod si8-ta-clean --ignore-not-found >/dev/null 2>&1
cat <<YAML | KI apply -f - >/dev/null 2>&1
apiVersion: v1
kind: Pod
metadata: { name: si8-ta-clean, labels: { app.kubernetes.io/name: si8-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(ta_image)
      command: ["python", "-c", "import os,psycopg; c=psycopg.connect(os.environ['TA_DB_URL'], autocommit=True); c.execute('DROP SCHEMA IF EXISTS tascratch CASCADE'); print('dropped tascratch')"]
      env: [ { name: TA_DB_URL, valueFrom: { secretKeyRef: { name: ts-analysis-db, key: uri } } } ]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
YAML
for i in $(seq 1 30); do [[ "$(KI get pod si8-ta-clean -o jsonpath='{.status.phase}' 2>/dev/null)" =~ Succeeded|Failed ]] && break; sleep 2; done
KI logs si8-ta-clean 2>/dev/null | tail -1; KI delete pod si8-ta-clean --ignore-not-found >/dev/null 2>&1
KS delete pod si8-drv --ignore-not-found >/dev/null 2>&1; KI delete pod si8-sqll --ignore-not-found >/dev/null 2>&1
if [[ "${CLEAN_SOAK:-0}" == 1 ]]; then KS delete cronjob,cm,sa,role,rolebinding -l app.kubernetes.io/name=si8-soak --ignore-not-found >/dev/null 2>&1; echo "  soak objects removed"; else echo "  soak kept (CronJob cycle8-soak, ConfigMap cycle8-soak-results)"; fi
ok "cleanup done"
finish
