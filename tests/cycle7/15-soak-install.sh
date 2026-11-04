#!/usr/bin/env bash
# 24 h soak (design 8.4): install the hourly CronJob `cycle7-soak` (alarm-service image: PostgreSQL side + legacy-core GET list + bridge/ingest health + EVENTS size)
# writing ConfigMap cycle7-soak-results. The soak is NOT complete until 16-soak-final.sh reports 24 hourly records and the final-window checks pass.
# The script itself (d_soak.py) is delivered by a ConfigMap so the CronJob needs no image rebuild.
source "$(dirname "$0")/common.sh"
tools_up
KS get cm cycle7-soak-results >/dev/null 2>&1 || { KS create cm cycle7-soak-results --from-literal=started_at="$(date -u +%FT%TZ)" --from-literal=started_epoch="$(date +%s)" >/dev/null && KS label cm cycle7-soak-results app.kubernetes.io/name=si7-soak >/dev/null; }
KS create cm cycle7-soak-scripts --from-file=lib7.py="$CDIR/lib7.py" --from-file=d_soak.py="$CDIR/d_soak.py" --dry-run=client -o yaml | KS apply -f - >/dev/null
KS label cm cycle7-soak-scripts app.kubernetes.io/name=si7-soak --overwrite >/dev/null
cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: ServiceAccount
metadata: { name: si7-soak, labels: { app.kubernetes.io/name: si7-soak } }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: si7-soak, labels: { app.kubernetes.io/name: si7-soak } }
rules: [ { apiGroups: [""], resources: [configmaps], resourceNames: [cycle7-soak-results], verbs: [get, patch] } ]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: si7-soak, labels: { app.kubernetes.io/name: si7-soak } }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: si7-soak }
subjects: [ { kind: ServiceAccount, name: si7-soak } ]
---
apiVersion: batch/v1
kind: CronJob
metadata: { name: cycle7-soak, labels: { app.kubernetes.io/name: si7-soak } }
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
        metadata: { labels: { app.kubernetes.io/name: si7-soak } }
        spec:
          restartPolicy: Never
          serviceAccountName: si7-soak
          enableServiceLinks: false
          securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
          containers:
            - name: soak
              image: $(al_image)
              command: ["python", "/scripts/d_soak.py"]
              env:
                - { name: AL_DB_URL, valueFrom: { secretKeyRef: { name: alarm-service-db, key: uri } } }
              securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
              resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 256Mi } }
              volumeMounts: [ { name: s, mountPath: /scripts } ]
          volumes: [ { name: s, configMap: { name: cycle7-soak-scripts } } ]
YAML
ok "CronJob cycle7-soak installed (hourly at :05), results in ConfigMap cycle7-soak-results (started $(KS get cm cycle7-soak-results -o jsonpath='{.data.started_at}'))"
# first record right away (the previous closed hour) to prove the path end to end
J=cycle7-soak-first-$(date +%s)
KS create job "$J" --from=cronjob/cycle7-soak >/dev/null && KS wait --for=condition=complete job/"$J" --timeout=180s >/dev/null 2>&1
if [[ "$(KS get job "$J" -o jsonpath='{.status.succeeded}')" == 1 ]]; then ok "ad hoc soak job completed"; KS logs job/"$J" | tail -3 | cut -c1-400; else bad "ad hoc soak job failed"; KS logs job/"$J" | tail -5; fi
KS delete job "$J" --wait=false >/dev/null
finish
