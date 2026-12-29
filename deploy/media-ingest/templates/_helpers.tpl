{{- define "mi.labels" -}}
app.kubernetes.io/name: media-ingest
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: streaminsight
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "mi.selector" -}}
app.kubernetes.io/name: media-ingest
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}
{{- define "mi.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end -}}
{{- define "mi.containerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end -}}
{{- define "mi.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsUser }}
seccompProfile: { type: RuntimeDefault }
{{- end -}}
{{/* The upload-server Deployments that exist in this release, as MI_UPLOAD_SERVERS JSON */}}
{{- define "mi.uploadServers" -}}
{{- $out := dict -}}
{{- if .Values.uploadServers.sftp.enabled }}{{ $_ := set $out "sftp" (dict "deployment" "media-ingest-sftp" "port" .Values.uploadServers.sftp.port) }}{{ end -}}
{{- if .Values.uploadServers.ftp.enabled }}{{ $_ := set $out "ftp" (dict "deployment" "media-ingest-ftp" "port" .Values.uploadServers.ftp.port "passive_ports" (list (int .Values.uploadServers.ftp.passivePorts.from) (int .Values.uploadServers.ftp.passivePorts.to)) "masquerade_address" .Values.uploadServers.ftp.masqueradeAddress) }}{{ end -}}
{{- if .Values.uploadServers.smb.enabled }}{{ $_ := set $out "smb" (dict "deployment" "media-ingest-smb" "port" .Values.uploadServers.smb.port) }}{{ end -}}
{{- toJson $out -}}
{{- end -}}
{{- define "mi.validate" -}}
{{- if gt (int .Values.replicaCount) 2 -}}{{ fail "replicaCount is at most 2 (design 6.7)" }}{{- end -}}
{{- if and (or .Values.uploadServers.sftp.enabled .Values.uploadServers.smb.enabled) (not .Values.uploadServers.allowRootPods) -}}{{ fail "uploadServers.sftp/smb need root in the container: set uploadServers.allowRootPods=true (namespace PSA must allow it)" }}{{- end -}}
{{- if and .Values.uploadServers.ftp.enabled (not .Values.uploadServers.ftp.masqueradeAddress) -}}{{ fail "uploadServers.ftp.masqueradeAddress is required when FTP is enabled (passive mode behind the LoadBalancer)" }}{{- end -}}
{{- end -}}
{{/* env shared by the API and the migrate Job */}}
{{- define "mi.env" -}}
- name: MI_DB_URL
  valueFrom:
    secretKeyRef: { name: {{ .Values.database.secretName }}, key: {{ .Values.database.secretKey }} }
- { name: MI_DB_SCHEMA, value: {{ .Values.database.schema | quote }} }
- { name: MI_MEDIA_ROOT, value: {{ .Values.media.mountPath | quote }} }
- { name: MI_PQ_DIR, value: {{ printf "%s/pq" .Values.media.mountPath | quote }} }
- { name: MI_STAGING, value: {{ printf "%s/.staging" .Values.media.mountPath | quote }} }
- { name: MI_CACHE_DIR, value: "/tmp/media-ingest" }
- { name: MI_CATALOG_URL, value: {{ .Values.config.catalogUrl | quote }} }
- { name: MI_PQ_URL, value: {{ .Values.config.pqUrl | quote }} }
- name: MI_NAMESPACE
  valueFrom: { fieldRef: { fieldPath: metadata.namespace } }
- name: MI_WORKER_ID
  valueFrom: { fieldRef: { fieldPath: metadata.name } }
- { name: MI_SOURCES_SECRET, value: {{ .Values.secrets.sourcesName | quote }} }
- { name: MI_ACCOUNTS_SECRET, value: {{ .Values.secrets.accountsName | quote }} }
- { name: MI_ENABLED, value: {{ .Values.config.enabled | quote }} }
- { name: MI_ALLOWED_NETWORKS, value: {{ .Values.config.allowedNetworks | toJson | quote }} }
- { name: MEDIA_INGEST_DENY_CIDRS, value: {{ .Values.config.denyCidrs | toJson | quote }} }
- { name: MI_FOLDER_PREFIXES, value: {{ list (printf "%s/remote" .Values.media.mountPath) | toJson | quote }} }
- { name: MI_MAX_PARALLEL, value: {{ .Values.config.maxParallel | quote }} }
- { name: MI_LEASE_S, value: {{ .Values.config.leaseSeconds | quote }} }
- { name: MI_PUBLIC_HOST, value: {{ .Values.config.publicHost | quote }} }
- { name: MI_UPLOAD_SERVERS, value: {{ include "mi.uploadServers" . | quote }} }
- { name: MI_UPLOAD_NETWORKS_MAX, value: {{ .Values.uploadServers.allowedNetworksMax | toJson | quote }} }
- { name: MI_NFS_EXTERNAL_PATH, value: {{ .Values.uploadServers.nfs.externalPath | quote }} }
{{- end -}}
{{/* IPv4 address as a number */}}
{{- define "mi.ipv4Int" -}}
{{- $p := splitList "." . -}}
{{- add (mul (int (index $p 0)) 16777216) (mul (int (index $p 1)) 65536) (mul (int (index $p 2)) 256) (int (index $p 3)) -}}
{{- end -}}
{{/* Egress peers for FTP active mode: every allowed client network, without the pod and Service CIDRs inside it (the API
     rejects an `except` that is not a strict subnet of its `cidr`; a network inside those CIDRs is left out).
     Takes (dict "allowed" <cidrs> "deny" <cidrs>), returns {"peers": [...]} as JSON. */}}
{{- define "mi.clientPeers" -}}
{{- $peers := list -}}
{{- $deny := .deny -}}
{{- range $net := .allowed -}}
{{- $except := list -}}
{{- $inside := false -}}
{{- if not (contains ":" $net) -}}
{{- $n := splitList "/" $net -}}
{{- range $d := $deny -}}
{{- if not (contains ":" $d) -}}
{{- $c := splitList "/" $d -}}
{{- $short := min (int (index $n 1)) (int (index $c 1)) -}}
{{- $size := 1 -}}
{{- range until (int (sub 32 $short)) }}{{ $size = mul $size 2 }}{{ end -}}
{{- if eq (div (int64 (include "mi.ipv4Int" (index $n 0))) $size) (div (int64 (include "mi.ipv4Int" (index $c 0))) $size) -}}
{{- if gt (int (index $c 1)) (int (index $n 1)) }}{{ $except = append $except $d }}{{ else }}{{ $inside = true }}{{ end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $inside -}}
{{- $block := dict "cidr" $net -}}
{{- if $except }}{{ $_ := set $block "except" $except }}{{ end -}}
{{- $peers = append $peers (dict "ipBlock" $block) -}}
{{- end -}}
{{- end -}}
{{- toJson (dict "peers" $peers) -}}
{{- end -}}
