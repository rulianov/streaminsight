{{- define "ta.labels" -}}
app.kubernetes.io/name: ts-analysis
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "ta.api.selector" -}}
app.kubernetes.io/name: ts-analysis
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "ta.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "unconfined" <bool>): AppArmor Unconfined for the worker only */}}
{{- define "ta.containerSecurityContext" -}}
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
{{- define "ta.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* env shared by every container (API, worker, migrate) */}}
{{- define "ta.env" -}}
- name: TA_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: TA_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: TA_MEDIA_ROOTS, value: {{ .Values.mediaRoots | toJson | quote }} }
- { name: TA_PQ_DIR, value: {{ .Values.pqDir | default "" | quote }} }
- { name: TA_ID_BASE, value: {{ .Values.config.idBase | int64 | quote }} }
- { name: TA_HEARTBEAT_S, value: {{ .Values.config.heartbeatSeconds | quote }} }
- { name: TA_STALE_S, value: {{ .Values.config.staleSeconds | quote }} }
- { name: TA_MAX_ATTEMPTS, value: {{ .Values.config.maxAttempts | quote }} }
- { name: TA_REAP_S, value: {{ .Values.config.reapSeconds | quote }} }
- { name: TA_RETENTION_DAYS, value: {{ .Values.config.retentionDays | quote }} }
- { name: TA_VERSION, value: {{ .Chart.AppVersion | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
