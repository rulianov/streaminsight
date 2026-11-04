#!/usr/bin/env bash
# SCRATCH pipeline for the destructive / outage tests (sourced after common.sh). Everything lives in streaminsight-staging, label app.kubernetes.io/name=si7-scratch:
#   si7s-nats      own NATS server (JetStream, emptyDir) with stream EVENTS (si.v1.alarm.>) and KV SI_LEGACY_BRIDGE   (svc si7s-nats:4222)
#   si7s-legacy    legacy stand-in: BASELINE Store + ApiHandler on a scratch SQLite (PVC si7s-data, read-write, uid 0) + writer + /ctl   (svc si7s-legacy:80)
#   si7s-bridge    the real legacy-bridge image, PVC si7s-data readOnly, scratch NATS                                                     (svc si7s-bridge:80)
#   si7s-ingest    the real alarm-service image, role ingest, schema `alscratch` of database alarms, scratch NATS, anti-entropy every 20 s
#   si7s-api       the real alarm-service image, role api, schema `alscratch`, DB-down fallback to si7s-legacy                           (svc si7s-api:80)
# Outages: pod labels si7-block-pg / si7-block-nats turn into NetworkPolicies (egress to the shared PostgreSQL / the scratch NATS refused); removing the label ends them in the
# SAME process. The shared PostgreSQL, the shared NATS and legacy-core are never touched.
SCR_SCHEMA=alscratch
scr_img() { al_image; }
scr_policies() { # NATS: label-based (no IPs, so a restarted NATS pod with a new IP stays blocked): egress allowed to everything except the scratch NATS pod / the data namespace
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si7-block-nats, labels: { app.kubernetes.io/name: $SCR } }
spec:
  podSelector: { matchLabels: { si7-block-nats: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { podSelector: { matchExpressions: [ { key: si7-role, operator: NotIn, values: [si7s-nats] } ] } } ]
    - to: [ { namespaceSelector: { matchExpressions: [ { key: kubernetes.io/metadata.name, operator: NotIn, values: [$STG_NS] } ] } } ]
YAML
  # PostgreSQL (stable IPs): ipBlock except the service and pod addresses, as in cycle 6
  local pg_ips ex i
  pg_ips="$(K -n "$DATA_NS" get svc si-pg-rw -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-r -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-ro -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get pods -l cnpg.io/cluster=si-pg -o jsonpath='{range .items[*]}{.status.podIP}{" "}{end}')"
  ex=$(for i in $pg_ips; do echo -n "$i/32 "; done)
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si7-block-pg, labels: { app.kubernetes.io/name: $SCR } }
spec:
  podSelector: { matchLabels: { si7-block-pg: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $(echo $ex | sed 's/ /, /g') ] } } ]
YAML
}
# scr_pod <name> <image> <uid> <extra spec fragments...> : generic pod; env/args/mounts given as YAML via variables SP_ARGS SP_ENV SP_MOUNTS SP_VOLUMES SP_LABELS
scr_pod() {
  local name="$1" image="$2" uid="$3" svcport="${4:-}"
  KS delete pod "$name" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $name, labels: { app.kubernetes.io/name: $SCR, si7-role: $name${SP_LABELS:+, $SP_LABELS} } }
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
      resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 768Mi } }
      ${SP_PROBES:-}
      volumeMounts: [ ${SP_MOUNTS:-} ]
  volumes: [ ${SP_VOLUMES:-} ]
YAML
  if [[ -n "$svcport" ]]; then
    cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Service
metadata: { name: $name, labels: { app.kubernetes.io/name: $SCR } }
spec: { selector: { si7-role: $name }, ports: [ { port: ${SVC_PORT:-80}, targetPort: $svcport } ] }
YAML
  fi
}
scr_env_al() { # env block for the alarm-service scratch pods (schema alscratch, scratch NATS)
  cat <<YAML
        - { name: AL_DB_URL, valueFrom: { secretKeyRef: { name: alarm-service-db, key: uri } } }
        - { name: AL_DB_SCHEMA, value: $SCR_SCHEMA }
        - { name: AL_NATS_URL, value: "${SCR_NATS_URL:-nats://si7s-nats:4222}" }
        - { name: AL_LEGACY_URL, value: "http://si7s-legacy" }
        - { name: AL_LEGACY_FALLBACK, value: "${SCR_FALLBACK:-true}" }
        - { name: AL_ANTI_ENTROPY_S, value: "${SCR_AE:-20}" }
        - { name: AL_HTTP_PORT, value: "8080" }
YAML
}
scr_wait() { KS wait --for=condition=Ready pod/"$1" --timeout="${2:-120}s" >/dev/null; }
scr_up() {
  scr_down >/dev/null 2>&1
  KS create configmap si7s-scripts --from-file=w_legacy.py="$CDIR/w_legacy.py" >/dev/null && KS label cm si7s-scripts app.kubernetes.io/name=$SCR >/dev/null
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: si7s-data, labels: { app.kubernetes.io/name: $SCR } }
spec: { accessModes: [ReadWriteOnce], storageClassName: local-path, resources: { requests: { storage: 1Gi } } }
YAML
  # scratch NATS (store on a PVC so that the server pod can be deleted = restarted without losing its streams)
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: si7s-natsdata, labels: { app.kubernetes.io/name: $SCR } }
spec: { accessModes: [ReadWriteOnce], storageClassName: local-path, resources: { requests: { storage: 1Gi } } }
YAML
  scr_nats_pod || return 1
  scr_policies
  drv d_nats.py nats://si7s-nats:4222 setup | grep -q ok || return 1
  # migrate the scratch schema
  SP_RESTART=Never SP_ARGS='args: ["migrate"]' SP_ENV="$(scr_env_al)" scr_pod si7s-migrate "$(scr_img)" 10001
  local i; for ((i=0; i<60; i++)); do [[ "$(KS get pod si7s-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] && break; sleep 2; done
  [[ "$(KS get pod si7s-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] || return 1
  # legacy stand-in (root, as legacy-core), RW PVC
  SP_ARGS='command: ["python", "/scripts/w_legacy.py", "'"${SCR_RATE:-5}"'"]' SP_MOUNTS='{ name: d, mountPath: /data }, { name: s, mountPath: /scripts }' \
    SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si7s-data } }, { name: s, configMap: { name: si7s-scripts } }' scr_pod si7s-legacy "$(scr_img)" 0 8080
  scr_wait si7s-legacy || return 1
  scr_components
}
scr_nats_pod() {
  SP_ARGS='args: ["-js", "-sd", "/data", "-m", "8222"]' SP_MOUNTS='{ name: d, mountPath: /data }' SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si7s-natsdata } }' SVC_PORT=4222 \
    scr_pod si7s-nats nats:2.15.2-alpine 0 4222
  scr_wait si7s-nats
}
scr_nats_restart() { KS delete pod si7s-nats --wait=true >/dev/null 2>&1; scr_nats_pod && scr_policies; }
scr_components() { # bridge, ingest, api (idempotent re-creation)
  SP_ARGS='args: []' SP_MOUNTS='{ name: d, mountPath: /data, readOnly: true }, { name: t, mountPath: /tmp }' \
    SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si7s-data, readOnly: true } }, { name: t, emptyDir: {} }' \
    SP_ENV="        - { name: BRIDGE_DB, value: /data/streamscope.db }
        - { name: BRIDGE_NATS_URL, value: nats://si7s-nats:4222 }
        - { name: BRIDGE_KV_BUCKET, value: SI_LEGACY_BRIDGE }
        - { name: BRIDGE_HTTP_PORT, value: \"8080\" }${SCR_BRIDGE_ENV:-}" scr_pod si7s-bridge "$(lb_image)" 10001 8080
  SP_ARGS='args: ["ingest"]' SP_ENV="$(scr_env_al)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si7s-ingest "$(scr_img)" 10001 8080
  SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_al)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si7s-api "$(scr_img)" 10001 8080
  scr_wait si7s-bridge && scr_wait si7s-ingest && scr_wait si7s-api
}
scr_down() {
  KS delete pod,svc,pvc,cm,networkpolicy -l app.kubernetes.io/name=$SCR --ignore-not-found --wait=true >/dev/null 2>&1
  [[ -n "$(KS get pods -l app.kubernetes.io/name=$SCR -o name 2>/dev/null)" ]] && return 1
  # drop the scratch schema (only this one)
  KS exec -i si7-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['AL_DB_URL'], autocommit=True) as c: c.execute('DROP SCHEMA IF EXISTS alscratch CASCADE')" >/dev/null 2>&1
  return 0
}
SC() { echo "$1"; }
sc_ctl() { retry drv d_tool.py http "http://si7s-legacy:80/ctl/$1"; }

# ---- outage helpers ---------------------------------------------------------------------------------------------------------------
# NetworkPolicies do not cut ESTABLISHED connections, so an outage = label (new connections refused) + drop the existing ones:
#   nats: restart the SCRATCH nats-server container (JetStream state survives in the emptyDir); pg: pg_terminate_backend for the pod's client address.
scr_cut() { # <pod> nats|pg
  KS label pod "$1" "si7-block-$2=true" --overwrite >/dev/null; sleep 5
  if [[ $2 == nats ]]; then scr_nats_restart >/dev/null 2>&1
  else
    local ip; ip=$(KS get pod "$1" -o jsonpath='{.status.podIP}')
    KS exec -i si7-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['AL_DB_URL'], autocommit=True) as c:
    print('terminated', c.execute(\"select count(*) from (select pg_terminate_backend(pid) from pg_stat_activity where client_addr = %s and pid <> pg_backend_pid()) x\", ('$ip',)).fetchone()[0])" 2>&1
  fi
}
scr_restore() { KS label pod "$1" "si7-block-$2-" >/dev/null 2>&1; }
scr_restarts() { KS get pod "$1" -o jsonpath='{.status.containerStatuses[0].restartCount}'; }
scr_caught() { drv d_tool.py caughtup si7s-bridge si7s-api >/dev/null 2>&1; }
scr_wait_caught() { local t="${1:-60}" i; for ((i=0; i<t; i+=2)); do scr_caught && { echo "$i"; return 0; }; sleep 2; done; return 1; }
scr_fresh_if_big() { local n; n=$(drv d_tool.py http http://si7s-api/v1/alarms/stats 2>/dev/null | jq -r .rows 2>/dev/null); [[ -z "$n" || "$n" -gt "${1:-15000}" ]] && return 1 || return 0; }
scr_raised_msgs() { drv d_nats.py nats://si7s-nats:4222 subjects 'si.v1.alarm.>' | jq -r '."si.v1.alarm.raised" // 0'; }
