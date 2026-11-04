{{/* Object name: "legacy-bridge" (the alarms release, exactly as in chart 0.1.0) or nameOverride (a second release, for example legacy-bridge-scte35). */}}
{{- define "lb.name" -}}
{{ .Values.nameOverride | default "legacy-bridge" }}
{{- end -}}
{{- define "lb.labels" -}}
app.kubernetes.io/name: {{ include "lb.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "lb.selector" -}}
app.kubernetes.io/name: {{ include "lb.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "lb.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
