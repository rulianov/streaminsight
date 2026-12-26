{{- define "hs.fullname" -}}
{{- default .Release.Name .Values.fullnameOverride | trunc 52 | trimSuffix "-" -}}
{{- end -}}
{{- define "hs.labels" -}}
app.kubernetes.io/name: health-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "hs.selector" -}}
app.kubernetes.io/name: health-service
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "hs.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* Guards. A scratch release never shares the main Lease, schema, buckets or subjects and never takes a route; the main release can never publish to a scratch subject. */}}
{{- define "hs.validate" -}}
{{- if .Values.scratch -}}
{{- if eq .Values.database.schema "public" -}}{{ fail "a scratch release needs its own database.schema (not public)" }}{{- end -}}
{{- if eq .Values.config.kvNodeState "NODE_STATE" -}}{{ fail "a scratch release needs its own config.kvNodeState (not NODE_STATE)" }}{{- end -}}
{{- if eq .Values.config.kvSourceState "SOURCE_STATE" -}}{{ fail "a scratch release needs its own config.kvSourceState (not SOURCE_STATE)" }}{{- end -}}
{{- if or (eq .Values.config.eventSubjectLive "si.v1.health.event") (eq .Values.config.eventSubjectShadow "si.v1.health.shadow.event") -}}{{ fail "a scratch release needs its own event subjects (not the main ones): the notifier must never see scratch events" }}{{- end -}}
{{- if or .Values.route.enabled .Values.dbRoute.enabled -}}{{ fail "a scratch release must not enable a route" }}{{- end -}}
{{- end -}}
{{- $mounts := list -}}
{{- range .Values.volumes -}}{{- $mounts = append $mounts .mountPath -}}{{- end -}}
{{- range .Values.storage.categories -}}
{{- if not (has .mount $mounts) -}}{{ fail (printf "storage.categories %s: mount %s is not a volumes mountPath" .key .mount) }}{{- end -}}
{{- end -}}
{{- if not (has .Values.config.eventSubject (list "shadow" "live")) -}}{{ fail "config.eventSubject must be shadow or live" }}{{- end -}}
{{- if not (has .Values.config.nodeInMessage (list "auto" "always" "never")) -}}{{ fail "config.nodeInMessage must be auto, always or never" }}{{- end -}}
{{- if gt (int .Values.database.poolMax) 5 -}}{{ fail "database.poolMax is hard-capped at 5 per pod" }}{{- end -}}
{{- if lt (int .Values.terminationGracePeriodSeconds) (add (int .Values.config.httpGraceSeconds) (int .Values.config.httpInflightSeconds) (int .Values.config.drainSeconds) 3) -}}{{ fail "terminationGracePeriodSeconds must be at least config.httpGraceSeconds + httpInflightSeconds + drainSeconds + 3" }}{{- end -}}
{{- end -}}
{{- define "hs.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
seccompProfile: { type: RuntimeDefault }
appArmorProfile: { type: RuntimeDefault }        # no child processes: the containerd AppArmor denial of plan 10.5 does not apply
{{- end -}}
{{- define "hs.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
fsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* A scratch release with `disks: []` mounts no PVC (cycle 15) and therefore sizes nothing either. */}}
{{- define "hs.noPvc" -}}
{{- if and .Values.scratch (not .Values.disks) -}}true{{- end -}}
{{- end -}}
{{- define "hs.storageJson" -}}
{{- if and .Values.storage.enabled (not (include "hs.noPvc" .)) -}}{{- toJson .Values.storage.categories -}}{{- else -}}[]{{- end -}}
{{- end -}}
{{- define "hs.disksJson" -}}
{{- $out := list -}}
{{- range .Values.disks -}}
{{- $out = append $out (dict "label" .label "logical" .logical "mount" .mountPath) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}
{{/* env shared by the service and the migrate Job */}}
{{- define "hs.env" -}}
- name: HS_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: HS_DB_POOL_MAX, value: {{ .Values.database.poolMax | quote }} }
- { name: HS_DB_POOL_API, value: {{ .Values.database.poolApi | quote }} }
- { name: HS_DB_POOL_TIMEOUT_S, value: {{ .Values.database.poolTimeoutSeconds | quote }} }
- { name: HS_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: HS_NATS_URL, value: {{ .Values.config.natsUrl | quote }} }
- { name: HS_STREAM, value: {{ .Values.config.stream | quote }} }
- { name: HS_KV_NODE_STATE, value: {{ .Values.config.kvNodeState | quote }} }
- { name: HS_KV_SOURCE_STATE, value: {{ .Values.config.kvSourceState | quote }} }
- { name: HS_KV_SOURCE_DETAIL, value: {{ .Values.config.kvSourceDetail | default "SOURCE_DETAIL" | quote }} }
- { name: HS_KV_BRIDGE, value: {{ .Values.config.kvBridge | quote }} }
- { name: HS_EVENT_SUBJECT, value: {{ .Values.config.eventSubject | quote }} }
- { name: HS_EVENT_SUBJECT_SHADOW, value: {{ .Values.config.eventSubjectShadow | quote }} }
- { name: HS_EVENT_SUBJECT_LIVE, value: {{ .Values.config.eventSubjectLive | quote }} }
- { name: HS_INGEST_NAMESPACE, value: {{ .Values.config.ingestNamespace | quote }} }
- { name: HS_APP_NAMESPACES, value: {{ join "," .Values.config.appNamespaces | quote }} }
- { name: HS_LEASE_NAME, value: {{ include "hs.fullname" . | quote }} }
- { name: HS_PRIMARY_NODE, value: {{ .Values.config.primaryNode | quote }} }
- { name: HS_NODE_IN_MESSAGE, value: {{ .Values.config.nodeInMessage | quote }} }
- { name: HS_RETENTION_DAYS, value: {{ .Values.config.retentionDays | quote }} }
- { name: HS_SERVER_TIMEZONE, value: {{ .Values.config.serverTimezone | quote }} }
- { name: HS_PRODUCT_VERSION, value: {{ .Values.config.productVersion | quote }} }
- { name: HS_RMEM_MIN, value: {{ .Values.config.rmemMin | int64 | quote }} }
- { name: HS_RULE_RMEM_MAX_LOW, value: {{ .Values.config.rules.rmemMaxLow | quote }} }
- { name: HS_RULE_NODE_STALE, value: {{ .Values.config.rules.nodeStale | quote }} }
- { name: HS_RULE_SOURCE_UNSCHEDULABLE, value: {{ .Values.config.rules.sourceUnschedulable | quote }} }
- { name: HS_RULE_SERVICE_CRASH, value: {{ .Values.config.rules.serviceCrash | quote }} }
- { name: HS_NODE_STALE_S, value: {{ .Values.config.nodeStaleSeconds | quote }} }
- { name: HS_NOTIFICATION_URL, value: {{ .Values.config.notificationUrl | quote }} }
- { name: HS_ALARM_URL, value: {{ .Values.config.alarmUrl | quote }} }
- { name: HS_ANALYSIS_URL, value: {{ .Values.config.analysisUrl | quote }} }
- { name: HS_REGISTRY_URL, value: {{ .Values.config.registryUrl | quote }} }
- { name: HS_REPORTS_URL, value: {{ .Values.config.reportsUrl | quote }} }
- { name: HS_OWNERS, value: {{ .Values.config.owners | toJson | quote }} }
- { name: HS_CACHE_OWNERS, value: {{ .Values.config.cacheOwners | toJson | quote }} }
- { name: HS_DISKS, value: {{ include "hs.disksJson" . | quote }} }
- { name: HS_STORAGE_CATEGORIES, value: {{ include "hs.storageJson" . | quote }} }
- { name: HS_STORAGE_SCAN_INTERVAL_S, value: {{ .Values.storage.intervalSeconds | quote }} }
- { name: HS_STORAGE_SCAN_TIMEOUT_S, value: {{ .Values.storage.timeoutSeconds | quote }} }
- { name: HS_STORAGE_SCAN_MAX_ENTRIES, value: {{ .Values.storage.maxEntries | int64 | quote }} }
- { name: HS_STORAGE_POSTGRES, value: {{ .Values.storage.postgres | quote }} }
- { name: HS_STORAGE_JETSTREAM, value: {{ .Values.storage.jetstream | quote }} }
- { name: HS_TELEMETRY_RECENT_S, value: {{ .Values.config.telemetryRecentSeconds | quote }} }
- { name: HS_DRAIN_S, value: {{ .Values.config.drainSeconds | quote }} }
- { name: HS_HTTP_GRACE_S, value: {{ .Values.config.httpGraceSeconds | quote }} }
- { name: HS_HTTP_INFLIGHT_S, value: {{ .Values.config.httpInflightSeconds | quote }} }
- { name: HS_VERSION, value: {{ .Chart.AppVersion | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
- name: POD_NAMESPACE
  valueFrom:
    fieldRef: { fieldPath: metadata.namespace }
{{- end -}}
