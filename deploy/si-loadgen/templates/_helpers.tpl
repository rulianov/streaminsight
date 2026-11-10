{{- define "c14.labels" -}}
app.kubernetes.io/part-of: streaminsight-bench
streaminsight.io/bench: c14
{{- end -}}
{{- define "c14.infraLabels" -}}
{{ include "c14.labels" . }}
streaminsight.io/bench-role: infra
{{- end -}}
{{- define "c14.workloadLabels" -}}
{{ include "c14.labels" . }}
streaminsight.io/bench-role: workload
{{- end -}}
{{- define "c14.natsUrl" -}}nats://c14-nats.{{ .Values.namespaces.bench }}.svc:4222{{- end -}}
{{- define "c14.podSecurity" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{- define "c14.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end -}}
{{/* every bench pod: the bench priority class and no ServiceAccount token unless the component needs the API */}}
{{- define "c14.common" -}}
priorityClassName: si-bench
enableServiceLinks: false
{{- end -}}
{{- define "c14.fail" -}}
{{- required "images.loadgen is required" .Values.images.loadgen -}}
{{- required "images.sourceController is required" .Values.images.sourceController -}}
{{- required "images.probe is required" .Values.images.probe -}}
{{- end -}}
{{/* the same labels as one flow-style line (for use inside { ... }) */}}
{{- define "c14.flow" -}}app.kubernetes.io/part-of: streaminsight-bench, streaminsight.io/bench: c14{{- end -}}
{{- define "c14.flowInfra" -}}{{ include "c14.flow" . }}, streaminsight.io/bench-role: infra{{- end -}}
{{- define "c14.flowWorkload" -}}{{ include "c14.flow" . }}, streaminsight.io/bench-role: workload{{- end -}}
