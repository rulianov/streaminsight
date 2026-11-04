{{- define "lb.labels" -}}
app.kubernetes.io/name: legacy-bridge
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "lb.selector" -}}
app.kubernetes.io/name: legacy-bridge
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "lb.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
