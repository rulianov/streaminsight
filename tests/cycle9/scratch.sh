#!/usr/bin/env bash
# SCRATCH pipeline for the destructive / outage / retention / synthetic-load tests (sourced after common.sh). Existing namespaces, label app.kubernetes.io/name=si9-scratch (no namespace is created):
#   streaminsight-staging:
#     si9s-nats      own NATS server (JetStream on an emptyDir-like PVC) with stream TELEMETRY (si.v1.telemetry.>, 10 min, 768 MiB) and KV SI_LEGACY_BRIDGE         (svc si9s-nats:4222)
#     si9s-legacy    legacy stand-in AND reference R: BASELINE streamscope Store + ApiHandler + MonitorManager methods on a scratch SQLite (PVC si9s-data) + writer + /ctl   (svc si9s-legacy:80)
#     si9s-bridge    the real legacy-bridge image 1.2.0 (BRIDGE_TABLES=metrics,pid_metrics,srt_metrics), PVC si9s-data readOnly, scratch NATS                     (svc si9s-bridge:80)
#     si9s-writer    the real metrics-service image, role writer, schema `msscratch` of database metrics, scratch NATS, anti-entropy every 20 s
#     si9s-api       the real metrics-service image, role api, schema `msscratch`, live adapters + DB-down fallback pointed at si9s-legacy                          (svc si9s-api:80)
# Outages: pod labels si9-block-pg / si9-block-nats turn into NetworkPolicies (egress refused, new connections only); the scripts also drop the established ones.
# The shared PostgreSQL, the shared NATS, the real metrics-service and legacy-core are never touched.
SCR_SCHEMA=msscratch
scr_policies() {
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si9-block-nats, labels: { app.kubernetes.io/name: $SCR } }
spec:
  podSelector: { matchLabels: { si9-block-nats: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { podSelector: { matchExpressions: [ { key: si9-role, operator: NotIn, values: [si9s-nats] } ] } } ]
    - to: [ { namespaceSelector: { matchExpressions: [ { key: kubernetes.io/metadata.name, operator: NotIn, values: [$STG_NS] } ] } } ]
YAML
  local pg_ips ex i
  pg_ips="$(K -n "$DATA_NS" get svc si-pg-rw -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-r -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-ro -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get pods -l cnpg.io/cluster=si-pg -o jsonpath='{range .items[*]}{.status.podIP}{" "}{end}')"
  ex=$(for i in $pg_ips; do echo -n "$i/32 "; done)
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si9-block-pg, labels: { app.kubernetes.io/name: $SCR } }
spec:
  podSelector: { matchLabels: { si9-block-pg: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $(echo $ex | sed 's/ /, /g') ] } } ]
YAML
}
# scr_pod <name> <image> <uid> [svc-target-port]   (env/args/mounts via SP_ARGS SP_ENV SP_MOUNTS SP_VOLUMES SP_LABELS SP_RESTART SP_NS SP_RES)
scr_pod() {
  local name="$1" image="$2" uid="$3" svcport="${4:-}" ns="${SP_NS:-$STG_NS}"
  K -n "$ns" delete pod "$name" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | K -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $name, labels: { app.kubernetes.io/name: $SCR, si9-role: $name${SP_LABELS:+, $SP_LABELS} } }
spec:
  restartPolicy: ${SP_RESTART:-Always}
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 5
  securityContext: { runAsUser: $uid, runAsGroup: $uid, $([[ $uid != 0 ]] && echo 'runAsNonRoot: true, ')seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $image
      ${SP_ARGS:-}
      env:
        - { name: POD_NAME, valueFrom: { fieldRef: { fieldPath: metadata.name } } }
${SP_ENV:-}
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: ${SP_RES:-"{ requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 1Gi } }"}
      ${SP_PROBES:-}
      volumeMounts: [ ${SP_MOUNTS:-} ]
  volumes: [ ${SP_VOLUMES:-} ]
YAML
  if [[ -n "$svcport" ]]; then
    cat <<YAML | K -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Service
metadata: { name: $name, labels: { app.kubernetes.io/name: $SCR } }
spec: { selector: { si9-role: $name }, ports: [ { port: ${SVC_PORT:-80}, targetPort: $svcport } ] }
YAML
  fi
}
scr_env_ms() { # env block for the metrics-service scratch pods (schema msscratch, scratch NATS)
  cat <<YAML
        - { name: MS_DB_URL, valueFrom: { secretKeyRef: { name: metrics-service-db, key: uri } } }
        - { name: MS_DB_SCHEMA, value: $SCR_SCHEMA }
        - { name: MS_NATS_URL, value: "${SCR_NATS_URL:-nats://si9s-nats:4222}" }
        - { name: MS_LEGACY_URL, value: "http://si9s-legacy" }
        - { name: MS_PROBE_URL, value: "" }
        - { name: MS_LEGACY_FALLBACK, value: "${SCR_FALLBACK:-true}" }
        - { name: MS_ANTI_ENTROPY_S, value: "${SCR_AE:-20}" }
        - { name: MS_ANTI_ENTROPY_ALL_S, value: "${SCR_AE_ALL:-120}" }
        - { name: MS_RAW_RETENTION_HOURS, value: "${SCR_RAW_H:-192}" }
        - { name: MS_RETENTION_DAYS, value: "${SCR_DAYS:-30}" }
        - { name: MS_HTTP_PORT, value: "8080" }${SCR_MS_ENV:-}
YAML
}
scr_wait() { KS wait --for=condition=Ready pod/"$1" --timeout="${2:-120}s" >/dev/null; }
scr_up() {
  scr_down >/dev/null 2>&1
  KS create configmap si9s-scripts --from-file=w_legacy.py="$CDIR/w_legacy.py" >/dev/null && KS label cm si9s-scripts app.kubernetes.io/name=$SCR >/dev/null
  local pvc
  for pvc in si9s-data si9s-natsdata; do
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: $pvc, labels: { app.kubernetes.io/name: $SCR } }
spec: { accessModes: [ReadWriteOnce], storageClassName: local-path, resources: { requests: { storage: 2Gi } } }
YAML
  done
  scr_nats_pod || return 1
  scr_policies
  drv d_nats.py nats://si9s-nats:4222 setup | grep -q ok || return 1
  SP_RESTART=Never SP_ARGS='args: ["migrate"]' SP_ENV="$(scr_env_ms)" scr_pod si9s-migrate "$(ms_image)" 10001
  local i; for ((i=0; i<60; i++)); do [[ "$(KS get pod si9s-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] && break; sleep 2; done
  [[ "$(KS get pod si9s-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] || { KS logs si9s-migrate | tail -5; return 1; }
  scr_legacy_pod || return 1
  scr_components || return 1
  ctl "rate?n=${SCR_RATE:-1}" >/dev/null     # the stand-in writer starts only after the bridge's first start: every row is inside the bridge window (no pre-window history)
}
scr_legacy_pod() { # the legacy stand-in = reference R (root, as legacy-core), RW scratch PVC; N sources at rate 0 until /ctl/rate
  SP_ARGS="command: [\"python\", \"/scripts/w_legacy.py\", \"${SCR_SOURCES:-8}\", \"0.0001\", \"/data/streamscope.db\"]" SP_MOUNTS='{ name: d, mountPath: /data }, { name: s, mountPath: /scripts }' \
    SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si9s-data } }, { name: s, configMap: { name: si9s-scripts } }' scr_pod si9s-legacy "$(core_image)" 0 8080
  scr_wait si9s-legacy
}
scr_nats_pod() {
  SP_ARGS='args: ["-js", "-sd", "/data", "-m", "8222"]' SP_MOUNTS='{ name: d, mountPath: /data }' SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si9s-natsdata } }' SVC_PORT=4222 \
    scr_pod si9s-nats "$(KS get sts nats -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || echo nats:2.15.2-alpine)" 0 4222
  scr_wait si9s-nats
}
scr_nats_restart() { KS delete pod si9s-nats --wait=true >/dev/null 2>&1; scr_nats_pod && scr_policies; }
scr_components() { # bridge, writer, api (idempotent re-creation)
  SP_ARGS='args: []' SP_MOUNTS='{ name: d, mountPath: /data, readOnly: true }, { name: t, mountPath: /tmp }' \
    SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si9s-data, readOnly: true } }, { name: t, emptyDir: {} }' \
    SP_ENV="        - { name: BRIDGE_DB, value: /data/streamscope.db }
        - { name: BRIDGE_TABLES, value: \"metrics,pid_metrics,srt_metrics\" }
        - { name: BRIDGE_NATS_URL, value: nats://si9s-nats:4222 }
        - { name: BRIDGE_KV_BUCKET, value: SI_LEGACY_BRIDGE }
        - { name: BRIDGE_HTTP_PORT, value: \"8080\" }${SCR_BRIDGE_ENV:-}" scr_pod si9s-bridge "$(lb_image)" 10001 8080
  SP_ARGS='args: ["writer"]' SP_ENV="$(scr_env_ms)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' SP_RES='{ requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 2Gi } }' \
    scr_pod si9s-writer "$(ms_image)" 10001 8080
  SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_ms)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si9s-api "$(ms_image)" 10001 8080
  scr_wait si9s-bridge && scr_wait si9s-writer && scr_wait si9s-api
}
scr_down() {
  KS delete pod,svc,pvc,cm,networkpolicy -l app.kubernetes.io/name=$SCR --ignore-not-found --wait=true >/dev/null 2>&1
  [[ -n "$(KS get pods -l app.kubernetes.io/name=$SCR -o name 2>/dev/null)" ]] && return 1
  # drop the scratch schema (only this one)
  KS exec -i si9-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['MS_DB_URL'], autocommit=True) as c: c.execute('DROP SCHEMA IF EXISTS msscratch CASCADE')" >/dev/null 2>&1
  return 0
}
ctl() { retry drv d_tool.py http "http://si9s-legacy:80/ctl/$1"; }
scr_wait_caught() { # scr_wait_caught <seconds> : the scratch bridge and writer are caught up (prints the seconds it took)
  local t="${1:-90}" i
  for ((i=0; i<t; i+=3)); do
    local b w; b=$(drv d_tool.py http http://si9s-bridge:80/status 2>/dev/null | jq -r '(.lag_s // 99) < 3 and (.last_error == null)')
    w=$(drv d_tool.py http http://si9s-api:80/v1/metrics/stats 2>/dev/null | jq -r '.ingest.status == "ok" and ((.ingest.lag_s // 99) < 3)')
    [[ "$b" == true && "$w" == true ]] && { echo "$i"; return 0; }; sleep 3
  done; return 1
}
# NetworkPolicies do not cut ESTABLISHED connections: outage = label (new connections refused) + drop the existing ones
#   pg: pg_terminate_backend for the scratch pods' backends (application_name is empty: kill by usename + client_addr of the pod); nats: restart the SCRATCH nats pod; legacy down: delete the stand-in pod.
pg_block() { KS label pod "$1" si9-block-pg=true --overwrite >/dev/null; KS exec si9-drv -- python -c "
import os, psycopg
c = psycopg.connect(os.environ['MS_DB_URL'], autocommit=True)
ip = '$(KS get pod "$1" -o jsonpath='{.status.podIP}')'
print(c.execute(\"select count(pg_terminate_backend(pid)) from pg_stat_activity where client_addr = %s\", (ip,)).fetchone()[0])" >/dev/null; }
pg_unblock() { KS label pod "$1" si9-block-pg- >/dev/null; }
