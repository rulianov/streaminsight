#!/usr/bin/env bash
# 24 h soak (design 10.5): install the hourly CronJob `cycle8-soak` (scte35-service image: PostgreSQL side + legacy-core GET list + bridge/ingest health + EVENTS size)
# writing ConfigMap cycle8-soak-results. The soak is NOT complete until 16-soak-final.sh reports 24 hourly records and the final-window checks pass.
# The window start (ConfigMap key soak_start_ts) is the later of the bridge window start and the last SOAK_RESET=1 install.
# The script itself (d_soak.py) is delivered by a ConfigMap so the CronJob needs no image rebuild.
source "$(dirname "$0")/common.sh"
tools_up
# SOAK_RESET=1 (fix release restart): archive nothing here (the old records were saved by the tester), delete the results ConfigMap and start a NEW window now. The window start is stored in the ConfigMap
# (soak_start_ts, epoch) and handed to the CronJob (SOAK_WINDOW_START) and to 16-soak-final.sh; the window ends 24 h later. Run this after the redeploy and the purge.
if [[ "${SOAK_RESET:-0}" == 1 ]]; then
  KS delete cm cycle8-soak-results --ignore-not-found >/dev/null
  KS create cm cycle8-soak-results --from-literal=started_at="$(date -u +%FT%TZ)" --from-literal=started_epoch="$(date +%s)" --from-literal=soak_start_ts="$(python3 -c 'import time;print(time.time())')" --from-literal=release="fix release scte35-service 1.0.1 / ts-analysis 1.1.1 / legacy-bridge-scte35 1.1.1 + native purge" >/dev/null && KS label cm cycle8-soak-results app.kubernetes.io/name=si8-soak >/dev/null
fi
KS get cm cycle8-soak-results >/dev/null 2>&1 || { KS create cm cycle8-soak-results --from-literal=started_at="$(date -u +%FT%TZ)" --from-literal=started_epoch="$(date +%s)" >/dev/null && KS label cm cycle8-soak-results app.kubernetes.io/name=si8-soak >/dev/null; }
KS create cm cycle8-soak-scripts --from-file=lib8.py="$CDIR/lib8.py" --from-file=d_soak.py="$CDIR/d_soak.py" --dry-run=client -o yaml | KS apply -f - >/dev/null
KS label cm cycle8-soak-scripts app.kubernetes.io/name=si8-soak --overwrite >/dev/null
cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: ServiceAccount
metadata: { name: si8-soak, labels: { app.kubernetes.io/name: si8-soak } }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: si8-soak, labels: { app.kubernetes.io/name: si8-soak } }
rules: [ { apiGroups: [""], resources: [configmaps], resourceNames: [cycle8-soak-results], verbs: [get, patch] } ]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: si8-soak, labels: { app.kubernetes.io/name: si8-soak } }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: si8-soak }
subjects: [ { kind: ServiceAccount, name: si8-soak } ]
---
apiVersion: batch/v1
kind: CronJob
metadata: { name: cycle8-soak, labels: { app.kubernetes.io/name: si8-soak } }
spec:
  schedule: "5 * * * *"
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 2
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      backoffLimit: 2
      activeDeadlineSeconds: 600
      template:
        metadata: { labels: { app.kubernetes.io/name: si8-soak } }
        spec:
          restartPolicy: Never
          serviceAccountName: si8-soak
          enableServiceLinks: false
          securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
          containers:
            - name: soak
              image: $(sc_image)
              command: ["python", "/scripts/d_soak.py"]
              env:
                - { name: SOAK_WINDOW_START, value: "$(KS get cm cycle8-soak-results -o jsonpath='{.data.soak_start_ts}')" }
                - { name: SC_DB_URL, valueFrom: { secretKeyRef: { name: scte35-service-db, key: uri } } }
              securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
              resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 256Mi } }
              volumeMounts: [ { name: s, mountPath: /scripts } ]
          volumes: [ { name: s, configMap: { name: cycle8-soak-scripts } } ]
YAML
ok "CronJob cycle8-soak installed (hourly at :05), results in ConfigMap cycle8-soak-results (started $(KS get cm cycle8-soak-results -o jsonpath='{.data.started_at}'))"
# first record right away (the previous closed hour) to prove the path end to end
J=cycle8-soak-first-$(date +%s)
KS create job "$J" --from=cronjob/cycle8-soak >/dev/null && KS wait --for=condition=complete job/"$J" --timeout=180s >/dev/null 2>&1
if [[ "$(KS get job "$J" -o jsonpath='{.status.succeeded}')" == 1 ]]; then ok "ad hoc soak job completed"; KS logs job/"$J" | tail -3 | cut -c1-400; else bad "ad hoc soak job failed"; KS logs job/"$J" | tail -5; fi
KS delete job "$J" --wait=false >/dev/null
finish
