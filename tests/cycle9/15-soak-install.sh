#!/usr/bin/env bash
# 24 h soak (design 8.2 G3/G9): install the hourly CronJob `cycle9-soak` (metrics-service image: P vs L /api/metrics, writer/bridge health, rollup and partition freshness, duplicates, probe rows)
# writing ConfigMap cycle9-soak-results. The soak is NOT complete until 16-soak-final.sh reports 24 hourly records and the final-window checks pass. SOAK_RESET=1 starts a new window now.
source "$(dirname "$0")/common.sh"
tools_up
if [[ "${SOAK_RESET:-0}" == 1 ]]; then
  KS delete cm cycle9-soak-results --ignore-not-found >/dev/null
  KS create cm cycle9-soak-results --from-literal=started_at="$(date -u +%FT%TZ)" --from-literal=started_epoch="$(date +%s)" --from-literal=soak_start_ts="$(now)" >/dev/null && KS label cm cycle9-soak-results app.kubernetes.io/name=si9-soak >/dev/null
fi
KS get cm cycle9-soak-results >/dev/null 2>&1 || { KS create cm cycle9-soak-results --from-literal=started_at="$(date -u +%FT%TZ)" --from-literal=started_epoch="$(date +%s)" --from-literal=soak_start_ts="$(now)" >/dev/null && KS label cm cycle9-soak-results app.kubernetes.io/name=si9-soak >/dev/null; }
KS create cm cycle9-soak-scripts --from-file=lib9.py="$CDIR/lib9.py" --from-file=d_soak.py="$CDIR/d_soak.py" --dry-run=client -o yaml | KS apply -f - >/dev/null
KS label cm cycle9-soak-scripts app.kubernetes.io/name=si9-soak --overwrite >/dev/null
cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: ServiceAccount
metadata: { name: si9-soak, labels: { app.kubernetes.io/name: si9-soak } }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: si9-soak, labels: { app.kubernetes.io/name: si9-soak } }
rules: [ { apiGroups: [""], resources: [configmaps], resourceNames: [cycle9-soak-results], verbs: [get, patch] } ]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: si9-soak, labels: { app.kubernetes.io/name: si9-soak } }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: si9-soak }
subjects: [ { kind: ServiceAccount, name: si9-soak } ]
---
apiVersion: batch/v1
kind: CronJob
metadata: { name: cycle9-soak, labels: { app.kubernetes.io/name: si9-soak } }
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
        metadata: { labels: { app.kubernetes.io/name: si9-soak } }
        spec:
          restartPolicy: Never
          serviceAccountName: si9-soak
          enableServiceLinks: false
          securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
          containers:
            - name: soak
              image: $(ms_image)
              command: ["python", "/scripts/d_soak.py"]
              env:
                - { name: SOAK_WINDOW_START, value: "$(KS get cm cycle9-soak-results -o jsonpath='{.data.soak_start_ts}')" }
                - { name: PYTHONPATH, value: /scripts }
                - { name: POD_NAMESPACE, valueFrom: { fieldRef: { fieldPath: metadata.namespace } } }
                - { name: MS_DB_URL, valueFrom: { secretKeyRef: { name: metrics-service-db, key: uri } } }
              securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
              resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 256Mi } }
              volumeMounts: [ { name: s, mountPath: /scripts } ]
          volumes: [ { name: s, configMap: { name: cycle9-soak-scripts } } ]
YAML
ok "CronJob cycle9-soak installed (hourly at :05), results in ConfigMap cycle9-soak-results (started $(KS get cm cycle9-soak-results -o jsonpath='{.data.started_at}'))"
J=cycle9-soak-first-$(date +%s)
KS create job "$J" --from=cronjob/cycle9-soak >/dev/null && KS wait --for=condition=complete job/"$J" --timeout=180s >/dev/null 2>&1
if [[ "$(KS get job "$J" -o jsonpath='{.status.succeeded}')" == 1 ]]; then ok "ad hoc soak job completed"; KS logs job/"$J" | tail -3 | cut -c1-400; else bad "ad hoc soak job failed"; KS logs job/"$J" | tail -5; fi
KS delete job "$J" --wait=false >/dev/null
finish
