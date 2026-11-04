{{- define "pw.labels" -}}
app.kubernetes.io/name: probe-worker
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "pw.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{- define "pw.nodeLabels" -}}
app.kubernetes.io/name: probe-worker
app.kubernetes.io/component: node-prep
{{- end -}}
