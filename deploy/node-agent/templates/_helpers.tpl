{{- define "na.fullname" -}}
{{- default .Release.Name .Values.fullnameOverride | trunc 52 | trimSuffix "-" -}}
{{- end -}}
{{- define "na.labels" -}}
app.kubernetes.io/name: node-agent
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "na.selector" -}}
app.kubernetes.io/name: node-agent
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "na.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{/* Guards: the agent may read ONLY /sys/fs/cgroup and the configured node disk directories, all read-only. A later values edit cannot widen it to the host root,
     /proc, /etc, the runtime sockets or anything under them. */}}
{{- define "na.validate" -}}
{{- if and .Values.scratch (eq .Values.config.kvBucket "NODE_STATE") -}}{{ fail "a scratch release needs its own config.kvBucket (not NODE_STATE)" }}{{- end -}}
{{- range .Values.nodeDisks -}}
{{- if not (hasPrefix "/" .hostPath) -}}{{ fail (printf "nodeDisks hostPath %q must be absolute" .hostPath) }}{{- end -}}
{{- $p := .hostPath | trimSuffix "/" -}}
{{- if or (eq $p "") (has $p (list "/etc" "/proc" "/root" "/run" "/var/run" "/sys" "/dev" "/boot" "/home" "/var" "/var/lib" "/var/lib/kubelet" "/var/lib/rancher" "/var/lib/rancher/k3s")) -}}{{ fail (printf "nodeDisks hostPath %q is too broad: name the one directory whose free space is reported" .hostPath) }}{{- end -}}
{{- if or (contains "docker.sock" $p) (contains "containerd" $p) (contains ".." $p) (hasPrefix "/proc" $p) (hasPrefix "/etc" $p) (hasPrefix "/var/run" $p) (hasPrefix "/run" $p) (hasPrefix "/sys" $p) -}}{{ fail (printf "nodeDisks hostPath %q is not allowed" .hostPath) }}{{- end -}}
{{- end -}}
{{- end -}}
{{- define "na.diskMount" -}}
{{- printf "/host/disks/%s" (. | lower | replace " " "-") -}}
{{- end -}}
{{- define "na.nodeDisksJson" -}}
{{- $out := list -}}
{{- range .Values.nodeDisks -}}
{{- $out = append $out (dict "label" .label "mount" (include "na.diskMount" .label) "display" (printf "node:%s" .hostPath)) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}
