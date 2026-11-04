{{- define "al.labels" -}}
app.kubernetes.io/name: alarm-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "al.api.selector" -}}
app.kubernetes.io/name: alarm-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "al.ingest.selector" -}}
app.kubernetes.io/name: alarm-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: ingest
{{- end -}}
{{- define "al.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "unconfined" <bool>) */}}
{{- define "al.containerSecurityContext" -}}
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
{{- define "al.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* env shared by every container (API, ingest, migrate) */}}
{{- define "al.env" -}}
- name: AL_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: AL_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: AL_ID_BASE, value: {{ .Values.config.idBase | int64 | quote }} }
- { name: AL_RETENTION_DAYS, value: {{ .Values.config.retentionDays | quote }} }
- { name: AL_VERSION, value: {{ .Chart.AppVersion | quote }} }
- { name: AL_NATS_URL, value: {{ .Values.config.natsUrl | quote }} }
- { name: AL_STREAM, value: {{ .Values.config.stream | quote }} }
- { name: AL_SUBJECT_FILTER, value: {{ .Values.config.subjectFilter | quote }} }
- { name: AL_RESYNC_SUBJECT, value: {{ .Values.config.resyncSubject | quote }} }
- { name: AL_PUBLISH_RECORDED, value: {{ .Values.config.publishRecorded | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
