{{- define "pg.labels" -}}
app.kubernetes.io/name: probe-gateway
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "pg.selector" -}}
app.kubernetes.io/name: probe-gateway
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "pg.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{- define "pg.crNamespace" -}}
{{ .Values.config.namespace | default .Values.ingestNamespace }}
{{- end -}}
