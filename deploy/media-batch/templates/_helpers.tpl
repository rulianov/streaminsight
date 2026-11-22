{{- define "mb.labels" -}}
app.kubernetes.io/name: media-batch
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "mb.api.selector" -}}
app.kubernetes.io/name: media-batch
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "mb.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "unconfined" <bool>): AppArmor Unconfined for workers only */}}
{{- define "mb.containerSecurityContext" -}}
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
{{- define "mb.cacheDir" -}}
{{ .Values.data.mountPath }}/{{ .Values.data.cacheSubdir }}
{{- end -}}
{{/* env shared by every container */}}
{{- define "mb.env" -}}
- name: MB_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: MB_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: MB_MEDIA_ROOTS, value: {{ .Values.mediaRoots | toJson | quote }} }
- { name: MB_PQ_DIR, value: {{ .Values.pqDir | quote }} }
- { name: MB_CACHE_DIR, value: {{ include "mb.cacheDir" . | quote }} }
- { name: MB_CACHE_MANAGED, value: {{ .Values.cacheManagement.enabled | quote }} }
- { name: MB_CACHE_SETTINGS, value: {{ .Values.cacheManagement.defaults | toJson | quote }} }
- { name: MB_HEARTBEAT_S, value: {{ .Values.worker.heartbeatSeconds | quote }} }
- { name: MB_STALE_S, value: {{ .Values.worker.staleSeconds | quote }} }
- { name: MB_MAX_ATTEMPTS, value: {{ .Values.worker.maxAttempts | quote }} }
- { name: MB_REAP_INTERVAL_S, value: {{ .Values.worker.reapIntervalSeconds | quote }} }
- { name: MB_QUEUE_LIMIT, value: {{ .Values.worker.queueLimit | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
{{- define "mb.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
