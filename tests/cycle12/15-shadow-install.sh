#!/usr/bin/env bash
# Install the hourly shadow collector (design 11.2 SH): CronJob `cycle12-shadow` (probe-worker image, ns streaminsight-ingest, at :05) writing one record per closed hour into
# ConfigMap cycle12-shadow-results (keys h-<end epoch>). Scripts come from ConfigMap cycle12-shadow-scripts (no image rebuild). Read-only against legacy-core and NATS.
# The window is NOT complete until 16-shadow-final.sh reports 24 consecutive clean hourly records.
source "$(dirname "$0")/common.sh"
KI get cm cycle12-shadow-results >/dev/null 2>&1 || { KI create cm cycle12-shadow-results --from-literal=created_at="$(date -u +%FT%TZ)" --from-literal=created_epoch="$(date +%s)" >/dev/null && KI label cm cycle12-shadow-results app.kubernetes.io/name=si12-shadow >/dev/null; }
KI create cm cycle12-shadow-scripts --from-file=lib12.py="$CDIR/lib12.py" --from-file=d_shadow.py="$CDIR/d_shadow.py" --dry-run=client -o yaml | KI apply -f - >/dev/null
KI label cm cycle12-shadow-scripts app.kubernetes.io/name=si12-shadow --overwrite >/dev/null
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: ServiceAccount
metadata: { name: si12-shadow, labels: { app.kubernetes.io/name: si12-shadow } }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: si12-shadow, labels: { app.kubernetes.io/name: si12-shadow } }
rules: [ { apiGroups: [""], resources: [configmaps], resourceNames: [cycle12-shadow-results], verbs: [get, patch] } ]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: si12-shadow, labels: { app.kubernetes.io/name: si12-shadow } }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: si12-shadow }
subjects: [ { kind: ServiceAccount, name: si12-shadow } ]
---
apiVersion: batch/v1
kind: CronJob
metadata: { name: cycle12-shadow, labels: { app.kubernetes.io/name: si12-shadow } }
spec:
  schedule: "5 * * * *"
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 2
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      backoffLimit: 2
      activeDeadlineSeconds: 900
      template:
        metadata: { labels: { app.kubernetes.io/name: si12-shadow } }
        spec:
          restartPolicy: Never
          serviceAccountName: si12-shadow
          enableServiceLinks: false
          securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
          containers:
            - name: shadow
              image: $(probe_image)
              command: ["python", "-I", "/scripts/d_shadow.py"]
              env: [ { name: L_URL, value: "$L_URL" } ]
              securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
              resources: { requests: { cpu: 100m, memory: 192Mi }, limits: { memory: 768Mi } }
              volumeMounts: [ { name: s, mountPath: /scripts } ]
          volumes: [ { name: s, configMap: { name: cycle12-shadow-scripts } } ]
YAML
ok "CronJob cycle12-shadow installed (hourly at :05), results in ConfigMap cycle12-shadow-results (created $(KI get cm cycle12-shadow-results -o jsonpath='{.data.created_at}'))"
# first record right away (the previous closed hour; probes may have run only part of it) to prove the path end to end
J=cycle12-shadow-first-$(date +%s)
KI create job "$J" --from=cronjob/cycle12-shadow >/dev/null && KI wait --for=condition=complete job/"$J" --timeout=300s >/dev/null 2>&1
if [[ "$(KI get job "$J" -o jsonpath='{.status.succeeded}')" == 1 ]]; then ok "ad hoc shadow job completed"; KI logs job/"$J" | tail -3 | cut -c1-300; else bad "ad hoc shadow job failed"; KI logs job/"$J" | tail -5; fi
KI delete job "$J" --wait=false >/dev/null
finish
