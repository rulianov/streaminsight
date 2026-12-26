{{- define "sh.fullname" -}}
{{- default "share-service" .Values.fullnameOverride | trunc 52 | trimSuffix "-" -}}
{{- end -}}
{{- define "sh.labels" -}}
app.kubernetes.io/name: share-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "sh.selector" -}}
app.kubernetes.io/name: share-service
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
