{{- define "mi.labels" -}}
app.kubernetes.io/name: media-inspector
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "mi.api.selector" -}}
app.kubernetes.io/name: media-inspector
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "mi.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "unconfined" <bool>) */}}
{{- define "mi.containerSecurityContext" -}}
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
{{- define "mi.cacheDir" -}}
{{ .Values.data.mountPath }}/{{ .Values.data.cacheSubdir }}
{{- end -}}
{{- define "mi.peersDns" -}}
{{ default (printf "media-inspector-peers.%s.svc.cluster.local" .Release.Namespace) .Values.affinity.peersDns }}
{{- end -}}
{{/* env shared by every container */}}
{{- define "mi.env" -}}
- name: MI_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: MI_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: MI_MEDIA_ROOTS, value: {{ .Values.mediaRoots | toJson | quote }} }
- { name: MI_PQ_DIR, value: {{ .Values.pqDir | quote }} }
- { name: MI_PQ_URL, value: {{ .Values.pqUrl | quote }} }
- { name: MI_CACHE_DIR, value: {{ include "mi.cacheDir" . | quote }} }
- { name: MI_HEARTBEAT_S, value: {{ .Values.worker.heartbeatSeconds | quote }} }
- { name: MI_STALE_S, value: {{ .Values.worker.staleSeconds | quote }} }
- { name: MI_MAX_ATTEMPTS, value: {{ .Values.worker.maxAttempts | quote }} }
- { name: MI_REAP_INTERVAL_S, value: {{ .Values.worker.reapIntervalSeconds | quote }} }
- { name: MI_CACHE_MANAGED, value: {{ .Values.cacheManagement.enabled | quote }} }
- { name: MI_FRAMES_SIZE_LIMIT, value: {{ .Values.frames.sizeLimit | quote }} }
- { name: MI_CACHE_SETTINGS, value: {{ .Values.cacheManagement.defaults | toJson | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
- name: POD_IP
  valueFrom:
    fieldRef: { fieldPath: status.podIP }
{{- end -}}
{{- define "mi.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
