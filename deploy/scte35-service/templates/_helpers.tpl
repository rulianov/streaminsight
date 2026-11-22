{{- define "sc.labels" -}}
app.kubernetes.io/name: scte35-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "sc.api.selector" -}}
app.kubernetes.io/name: scte35-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "sc.ingest.selector" -}}
app.kubernetes.io/name: scte35-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: ingest
{{- end -}}
{{- define "sc.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "unconfined" <bool>) */}}
{{- define "sc.containerSecurityContext" -}}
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
{{- define "sc.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* env shared by every container (API, ingest, migrate) */}}
{{- define "sc.env" -}}
- name: SC_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: SC_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: SC_ID_BASE, value: {{ .Values.config.idBase | int64 | quote }} }
- { name: SC_RETENTION_DAYS, value: {{ .Values.config.retentionDays | quote }} }
- { name: SC_COUNTS_RETENTION_DAYS, value: {{ .Values.config.countsRetentionDays | default 400 | quote }} }
- { name: SC_VERSION, value: {{ .Chart.AppVersion | quote }} }
- { name: SC_NATS_URL, value: {{ .Values.config.natsUrl | quote }} }
- { name: SC_STREAM, value: {{ .Values.config.stream | quote }} }
- { name: SC_SUBJECT_FILTER, value: {{ .Values.config.subjectFilter | quote }} }
- { name: SC_RESYNC_SUBJECT, value: {{ .Values.config.resyncSubject | quote }} }
- { name: SC_INGEST_START, value: {{ .Values.config.ingestStart | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
