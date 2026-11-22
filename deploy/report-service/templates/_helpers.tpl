{{- define "rp.fullname" -}}
{{- default "report-service" .Values.fullnameOverride | trunc 52 | trimSuffix "-" -}}
{{- end -}}
{{- define "rp.labels" -}}
app.kubernetes.io/name: report-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "rp.selector" -}}
app.kubernetes.io/name: report-service
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "rp.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{- define "rp.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end -}}
{{- define "rp.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
fsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{- define "rp.env" -}}
- name: RP_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: RP_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: RP_DB_POOL_MAX, value: {{ .Values.database.poolMax | quote }} }
- { name: RP_DB_POOL_TIMEOUT_S, value: {{ .Values.database.poolTimeoutSeconds | quote }} }
- { name: RP_FILES_DIR, value: {{ .Values.files.mountPath | quote }} }
- { name: RP_METRICS_URL, value: {{ .Values.config.metricsUrl | quote }} }
- { name: RP_ALARMS_URL, value: {{ .Values.config.alarmsUrl | quote }} }
- { name: RP_SCTE35_URL, value: {{ .Values.config.scte35Url | quote }} }
- { name: RP_HEALTH_URL, value: {{ .Values.config.healthUrl | quote }} }
- { name: RP_NOTIFY_URL, value: {{ .Values.config.notifyUrl | quote }} }
- { name: RP_SOURCES_URL, value: {{ .Values.config.sourcesUrl | quote }} }
- { name: RP_SERVER_TIMEZONE, value: {{ .Values.config.serverTimezone | quote }} }
- { name: RP_DEFAULT_INSTANCE, value: {{ .Values.config.defaultInstance | quote }} }
- { name: RP_UPSTREAM_TIMEOUT_S, value: {{ .Values.config.upstreamTimeoutSeconds | quote }} }
- { name: RP_DELIVER_TIMEOUT_S, value: {{ .Values.config.deliverTimeoutSeconds | quote }} }
- { name: RP_PAGE_SIZE, value: {{ .Values.config.pageSize | quote }} }
- { name: RP_PARALLEL, value: {{ .Values.config.parallel | quote }} }
- { name: RP_RENDER_SLOTS, value: {{ .Values.config.renderSlots | quote }} }
- { name: RP_LEADER_TTL_S, value: {{ .Values.config.leaderTtlSeconds | quote }} }
- { name: RP_LEADER_RENEW_S, value: {{ .Values.config.leaderRenewSeconds | quote }} }
- { name: RP_SCHEDULER_INTERVAL_S, value: {{ .Values.config.schedulerIntervalSeconds | quote }} }
- { name: RP_SOURCES_INTERVAL_S, value: {{ .Values.config.sourcesIntervalSeconds | quote }} }
- { name: RP_FILE_DAYS, value: {{ .Values.config.fileDays | quote }} }
- { name: RP_HISTORY_DAYS, value: {{ .Values.config.historyDays | quote }} }
- { name: RP_STALE_RUN_S, value: {{ .Values.config.staleRunSeconds | quote }} }
- { name: RP_VERSION, value: {{ .Chart.AppVersion | quote }} }
- { name: XDG_CACHE_HOME, value: /tmp }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
