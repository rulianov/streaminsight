{{- define "pq.labels" -}}
app.kubernetes.io/name: pq-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "pq.api.selector" -}}
app.kubernetes.io/name: pq-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "pq.worker.selector" -}}
app.kubernetes.io/name: pq-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: worker
{{- end -}}
{{- define "pq.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* container securityContext shared by API, worker and the migrate Job */}}
{{- define "pq.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- if .Values.appArmorUnconfined }}
appArmorProfile: { type: Unconfined }
{{- end }}
{{- end -}}
{{/* env shared by every container */}}
{{- define "pq.env" -}}
- name: PQ_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: PQ_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: PQ_ROOTS, value: {{ .Values.roots | toJson | quote }} }
- { name: PQ_CACHE_EXCLUDE, value: {{ .Values.cacheExclude | quote }} }
- { name: PQ_CACHE_OWNER_URL, value: {{ .Values.cacheManagement.ownerUrl | quote }} }
- { name: PQ_CACHE_PIN_DAYS, value: {{ .Values.cacheManagement.pinDays | quote }} }
- { name: PQ_RESULTS_DIR, value: {{ .Values.results.mountPath | quote }} }
- { name: PQ_THREADS, value: {{ .Values.worker.threads | quote }} }
- { name: PQ_HEARTBEAT_S, value: {{ .Values.worker.heartbeatSeconds | quote }} }
- { name: PQ_STALE_S, value: {{ .Values.worker.staleSeconds | quote }} }
- { name: PQ_MAX_ATTEMPTS, value: {{ .Values.worker.maxAttempts | quote }} }
- { name: PQ_REAP_INTERVAL_S, value: {{ .Values.worker.reapIntervalSeconds | quote }} }
- { name: PQ_CATALOG_URL, value: {{ .Values.report.catalogUrl | quote }} }
- { name: PQ_INSPECTOR_URL, value: {{ .Values.report.inspectorUrl | quote }} }
- { name: PQ_REPORTS_MAX_BYTES, value: {{ .Values.report.maxBytes | quote }} }
- { name: PQ_MAX_REPORTS, value: {{ .Values.report.maxReports | quote }} }
- { name: PQ_REPORT_TZ, value: {{ .Values.report.timezone | quote }} }
- { name: XDG_CACHE_HOME, value: /tmp }    # fontconfig/WeasyPrint caches (read-only root filesystem)
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
{{- define "pq.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
