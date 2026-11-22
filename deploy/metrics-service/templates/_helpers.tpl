{{/* Worst-case PostgreSQL connections of this release (HPA maximum + 1 surge pod per Deployment, the migrate Job, one per enabled CronJob); fails the render above the role budget. */}}
{{- define "ms.dbBudget" -}}
{{- $apiReplicas := ternary (int .Values.autoscaling.maxReplicas) (int .Values.api.replicaCount) (.Values.autoscaling.enabled) -}}
{{- $job := ternary 1 0 (.Values.database.migrate | default false) -}}
{{- $cron := add (ternary 1 0 (.Values.rollup.enabled | default false)) (ternary 1 0 (.Values.partitions.enabled | default false)) -}}
{{- $api := mul (int .Values.api.poolMax) (add $apiReplicas 1) -}}
{{- $writer := mul (int .Values.writer.poolMax) (add (int .Values.writer.replicaCount) 1) -}}
{{- $total := add $api $writer $job $cron -}}
{{- if and (gt (int .Values.api.poolMax) 0) (gt $total (int .Values.database.roleBudget)) -}}
{{- fail (printf "metrics-service worst-case PostgreSQL connections %d (api %d + writer %d + migrate Job %d + CronJobs %d) exceed database.roleBudget %d" $total $api $writer $job $cron (int .Values.database.roleBudget)) -}}
{{- end -}}
{{- $total -}}
{{- end -}}
{{- define "ms.labels" -}}
app.kubernetes.io/name: metrics-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "ms.api.selector" -}}
app.kubernetes.io/name: metrics-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "ms.writer.selector" -}}
app.kubernetes.io/name: metrics-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: writer
{{- end -}}
{{- define "ms.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "unconfined" <bool>) */}}
{{- define "ms.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .ctx.Values.runAsUser }}
runAsGroup: {{ .ctx.Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- if .unconfined }}
appArmorProfile: { type: Unconfined }
{{- end }}
{{- end -}}
{{- define "ms.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* env shared by every container (API, writer, CronJobs, migrate) */}}
{{- define "ms.env" -}}
- name: MS_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: MS_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: MS_RAW_RETENTION_HOURS, value: {{ .Values.config.rawRetentionHours | quote }} }
- { name: MS_RETENTION_DAYS, value: {{ .Values.config.retentionDays | quote }} }
- { name: MS_REPORT_ENABLED, value: {{ (.Values.reports).enabled | quote }} }
- { name: MS_REPORT_RETENTION_DAYS, value: {{ (.Values.reports).retentionDays | default 400 | quote }} }
- { name: MS_REPORT_LAG_S, value: {{ (.Values.reports).lagSeconds | default 90 | quote }} }
- { name: MS_REPORT_MAX_WINDOWS, value: {{ (.Values.reports).maxWindows | default 672 | quote }} }
- { name: MS_VERSION, value: {{ .Chart.AppVersion | quote }} }
- { name: MS_NATS_URL, value: {{ .Values.config.natsUrl | quote }} }
- { name: MS_STREAM, value: {{ .Values.config.stream | quote }} }
- { name: MS_SUBJECT_FILTER, value: {{ .Values.config.subjectFilter | quote }} }
- { name: MS_RESYNC_SUBJECT, value: {{ .Values.config.resyncSubject | quote }} }
- { name: MS_INGEST_START, value: {{ .Values.config.ingestStart | quote }} }
- { name: MS_PARTITIONS_AHEAD_HOURS, value: {{ .Values.config.partitionsAheadHours | quote }} }
- { name: MS_PARTITIONS_AHEAD_DAYS, value: {{ .Values.config.partitionsAheadDays | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
