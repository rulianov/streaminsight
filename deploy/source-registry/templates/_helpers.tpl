{{- define "sr.labels" -}}
app.kubernetes.io/name: source-registry
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "sr.api.selector" -}}
app.kubernetes.io/name: source-registry
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "sr.follower.selector" -}}
app.kubernetes.io/name: source-registry
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: follower
{{- end -}}
{{- define "sr.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* the namespace of LiveSources and Secrets: REG_NAMESPACE */}}
{{- define "sr.crNamespace" -}}
{{ .Values.config.namespace | default .Values.ingestNamespace }}
{{- end -}}
{{/* container securityContext; call with (dict "ctx" . "user" <uid> "unconfined" <bool>) */}}
{{- define "sr.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- if .unconfined }}
appArmorProfile: { type: Unconfined }
{{- end }}
{{- end -}}
{{/* env shared by the API and the follower (REG_* names are the Config fields) */}}
{{- define "sr.env" -}}
- { name: REG_MODE, value: {{ .Values.config.mode | quote }} }
- { name: REG_NAMESPACE, value: {{ include "sr.crNamespace" . | quote }} }
- { name: REG_VERSION, value: {{ .Chart.AppVersion | quote }} }
- name: POD_NAME
  valueFrom:
    fieldRef: { fieldPath: metadata.name }
{{- end -}}
