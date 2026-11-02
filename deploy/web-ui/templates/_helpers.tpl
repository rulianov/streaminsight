{{- define "web-ui.name" -}}web-ui{{- end -}}
{{- define "web-ui.labels" -}}
app.kubernetes.io/name: web-ui
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "web-ui.selector" -}}
app.kubernetes.io/name: web-ui
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
