{{- define "mc.labels" -}}
app.kubernetes.io/name: media-catalog
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "mc.api.selector" -}}
app.kubernetes.io/name: media-catalog
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "mc.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{- define "mc.legacyUrl" -}}
{{- /* unset (null) = the legacy-core Service of the release namespace; "" = legacy off, rendered verbatim */ -}}
{{ if kindIs "invalid" .Values.config.legacyUrl }}{{ printf "http://legacy-core.%s.svc.cluster.local" .Release.Namespace }}{{ else }}{{ .Values.config.legacyUrl }}{{ end }}
{{- end -}}
{{/* container securityContext; no AppArmor override: the catalog starts no subprocesses and sends no signals */}}
{{- define "mc.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end -}}
{{- define "mc.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* env shared by the API and the migrate Job */}}
{{- define "mc.env" -}}
- name: CAT_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: CAT_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: CAT_MEDIA_MOUNT, value: {{ .Values.media.mountPath | quote }} }
- { name: CAT_MEDIA_DIRS, value: {{ .Values.media.mediaDirs | toJson | quote }} }
- { name: CAT_MAX_UPLOAD_BYTES, value: {{ .Values.media.maxUploadBytes | int64 | quote }} }
- { name: CAT_LEGACY_URL, value: {{ include "mc.legacyUrl" . | quote }} }
- { name: CAT_ANALYZE_URL, value: {{ .Values.config.analyzeUrl | quote }} }
- { name: CAT_INUSE_URLS, value: {{ .Values.config.inUseUrls | toJson | quote }} }
- { name: CAT_IMPORT_INTERVAL_S, value: {{ .Values.config.importIntervalSeconds | quote }} }
- { name: CAT_UPLOAD_EXPIRY_S, value: {{ .Values.config.uploadExpirySeconds | quote }} }
- { name: CAT_LEASE_S, value: {{ .Values.config.leaseSeconds | quote }} }
- { name: CAT_UPLOAD_WRITE_MBPS, value: {{ .Values.config.uploadWriteMBps | quote }} }
- { name: CAT_JANITOR_INTERVAL_S, value: {{ .Values.config.janitorIntervalSeconds | quote }} }
- { name: CAT_PQ_DIR, value: {{ .Values.media.pqDir | default (printf "%s/pq" .Values.media.mountPath) | quote }} }
- { name: CAT_MAX_PQ_UPLOAD_BYTES, value: {{ .Values.media.maxPqUploadBytes | int64 | quote }} }
- { name: CAT_UPLOAD_QUOTAS, value: {{ .Values.media.uploadQuotas | toJson | quote }} }
- { name: CAT_CHECKSUMS, value: {{ ternary "1" "0" .Values.config.checksums | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
- name: POD_IP
  valueFrom:
    fieldRef: { fieldPath: status.podIP }
{{- end -}}
