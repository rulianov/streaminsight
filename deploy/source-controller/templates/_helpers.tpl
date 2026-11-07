{{- define "sc.labels" -}}
app.kubernetes.io/name: source-controller
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "sc.selector" -}}
app.kubernetes.io/name: source-controller
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "sc.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{- define "sc.saName" -}}source-controller{{- end -}}
