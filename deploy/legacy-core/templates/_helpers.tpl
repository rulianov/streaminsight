{{- define "legacy-core.name" -}}legacy-core{{- end -}}
{{- define "legacy-core.labels" -}}
app.kubernetes.io/name: legacy-core
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "legacy-core.selector" -}}
app.kubernetes.io/name: legacy-core
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
