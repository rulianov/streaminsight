{{- define "nt.fullname" -}}
{{- default .Release.Name .Values.fullnameOverride | trunc 52 | trimSuffix "-" -}}
{{- end -}}
{{- define "nt.labels" -}}
app.kubernetes.io/name: notification-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "nt.selector" -}}
app.kubernetes.io/name: notification-service
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "nt.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* Guards. testMode only in a scratch release, a scratch release never shares the main schema or the main webhook Secret, redirect needs test mode. */}}
{{- define "nt.validate" -}}
{{- if and .Values.testMode.enabled (not .Values.scratch) -}}{{ fail "testMode.enabled is only allowed in a scratch release (scratch=true): the main release must never redirect webhooks" }}{{- end -}}
{{- if and .Values.testMode.redirect (not .Values.testMode.enabled) -}}{{ fail "testMode.redirect needs testMode.enabled=true" }}{{- end -}}
{{- if and .Values.testMode.smtpRedirect (not .Values.testMode.enabled) -}}{{ fail "testMode.smtpRedirect needs testMode.enabled=true" }}{{- end -}}
{{- if and .Values.testMode.graphRedirect (not .Values.testMode.enabled) -}}{{ fail "testMode.graphRedirect needs testMode.enabled=true" }}{{- end -}}
{{- if and .Values.testMode.enabled (not .Values.testMode.redirect) (not .Values.testMode.smtpRedirect) (not .Values.testMode.graphRedirect) -}}{{ fail "testMode.enabled needs testMode.redirect (the in-cluster mock)" }}{{- end -}}
{{- if and .Values.scratch (eq .Values.database.schema "notify") -}}{{ fail "a scratch release needs its own database.schema (not notify)" }}{{- end -}}
{{- if and .Values.scratch (eq .Values.secrets.webhooksName "si-notify-webhooks") -}}{{ fail "a scratch release needs its own secrets.webhooksName (not si-notify-webhooks)" }}{{- end -}}
{{- if and .Values.scratch .Values.networkPolicy.allowInternet -}}{{ fail "a scratch release must set networkPolicy.allowInternet=false" }}{{- end -}}
{{- if and .Values.import.enabled (not .Values.import.fileSecret) -}}{{ fail "import.enabled needs import.fileSecret" }}{{- end -}}
{{- end -}}
{{- define "nt.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end -}}
{{- define "nt.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* env shared by the service, the migrate Job and the import Job */}}
{{- define "nt.env" -}}
- name: NT_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: NT_DB_POOL_MAX, value: {{ .Values.database.poolMax | quote }} }
- { name: NT_DB_POOL_API, value: {{ .Values.database.poolApi | quote }} }
- { name: NT_DB_POOL_TIMEOUT_S, value: {{ .Values.database.poolTimeoutSeconds | quote }} }
- { name: NT_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: NT_NATS_URL, value: {{ .Values.config.natsUrl | quote }} }
- { name: NT_STREAM, value: {{ .Values.config.stream | quote }} }
- { name: NT_ALARM_SUBJECT, value: {{ .Values.config.alarmSubject | quote }} }
- { name: NT_HEALTH_SUBJECT, value: {{ .Values.config.healthSubject | quote }} }
- { name: NT_KV_SOURCE_STATE, value: {{ .Values.config.kvSourceState | quote }} }
- { name: NT_KV_BRIDGE, value: {{ .Values.config.kvBridge | quote }} }
- { name: NT_INGEST_NAMESPACE, value: {{ .Values.config.ingestNamespace | quote }} }
- { name: NT_LEASE_NAME, value: {{ include "nt.fullname" . | quote }} }
- { name: NT_SECRET_NAME, value: {{ .Values.secrets.webhooksName | quote }} }
- { name: NT_CLUSTER_CIDRS, value: {{ join "," .Values.networkPolicy.exceptCidrs | quote }} }
- { name: NT_WEBHOOKS_IN_CLUSTER, value: {{ if or .Values.scratch .Values.networkPolicy.extraEgress (not .Values.networkPolicy.enabled) }}"true"{{ else }}"false"{{ end }} }
- { name: NT_DEFAULT_INSTANCE, value: {{ .Values.config.defaultInstance | quote }} }
- { name: NT_SERVER_TIMEZONE, value: {{ .Values.config.serverTimezone | quote }} }
- { name: NT_AGENT_VERSION, value: {{ .Values.config.agentVersion | quote }} }
- { name: NT_SMTP_TIMEOUT_S, value: {{ .Values.config.smtpTimeoutSeconds | quote }} }
- { name: NT_MAX_ALARM_AGE_S, value: {{ .Values.config.maxAlarmAgeSeconds | quote }} }
- { name: NT_FEED_STALE_S, value: {{ .Values.config.feedStaleSeconds | quote }} }
- { name: NT_PROBE_STALE_S, value: {{ .Values.config.probeStaleSeconds | quote }} }
- { name: NT_INDOUBT_POLICY, value: {{ .Values.config.indoubtPolicy | quote }} }
- { name: NT_RETRY, value: {{ .Values.config.retry | quote }} }
- { name: NT_HEARTBEAT_REQUIRES_HEALTHY, value: {{ .Values.config.heartbeatRequiresHealthy | quote }} }
- { name: NT_DRAIN_S, value: {{ .Values.config.drainSeconds | quote }} }
- { name: NT_REPORTS_URL, value: {{ .Values.config.reportsUrl | quote }} }
- { name: NT_INCIDENTS_URL, value: {{ .Values.config.incidentsUrl | quote }} }
- { name: NT_VERSION, value: {{ .Chart.AppVersion | quote }} }
{{- if .Values.testMode.enabled }}
- { name: NT_TEST_MODE, value: "true" }
{{- with .Values.testMode.redirect }}
- { name: NT_TEST_REDIRECT, value: {{ . | quote }} }
{{- end }}
{{- with .Values.testMode.smtpRedirect }}
- { name: NT_TEST_SMTP_REDIRECT, value: {{ . | quote }} }
{{- end }}
{{- with .Values.testMode.graphRedirect }}
- { name: NT_TEST_GRAPH_REDIRECT, value: {{ . | quote }} }
{{- end }}
{{- end }}
{{- with .Values.config.httpsProxy }}
- { name: HTTPS_PROXY, value: {{ . | quote }} }
{{- end }}
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
- name: POD_NAMESPACE
  valueFrom:
    fieldRef: { fieldPath: metadata.namespace }
{{- end -}}
