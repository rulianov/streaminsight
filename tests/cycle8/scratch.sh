#!/usr/bin/env bash
# SCRATCH pipeline for the destructive / outage / fan-out tests (sourced after common.sh). Everything lives in the EXISTING namespaces, label app.kubernetes.io/name=si8-scratch (no namespace is created):
#   streaminsight-staging:
#     si8s-nats      own NATS server (JetStream on a PVC) with stream EVENTS (si.v1.scte35.>) and KV SI_LEGACY_BRIDGE                         (svc si8s-nats:4222)
#     si8s-legacy    legacy stand-in: BASELINE streamscope Store + ApiHandler (legacy-core image) on a scratch SQLite (PVC si8s-data) + writer + /ctl  (svc si8s-legacy:80)
#     si8s-bridge    the real legacy-bridge image (BRIDGE_TABLES=scte35), PVC si8s-data readOnly, scratch NATS                                  (svc si8s-bridge:80)
#     si8s-ingest    the real scte35-service image, role ingest, schema `scscratch` of database scte35, scratch NATS, anti-entropy every 20 s
#     si8s-api       the real scte35-service image, role api, schema `scscratch`, DB-down fallback to si8s-legacy                              (svc si8s-api:80)
#     si8s-ref       the REFERENCE R: baseline Store + ApiHandler on an empty scratch SQLite (rate 0), rows loaded through POST /ctl/load      (svc si8s-ref:80)
#   streaminsight-ingest:
#     si8s-ta        scratch ts-analysis API (schema `tascratch` of the ts-analysis database), TA_LEGACY_URL = si8s-legacy, TA_DB_OWNERS = si8s-api   (svc si8s-ta:80)
# Outages: pod labels si8-block-pg / si8-block-nats / si8-block-legacy turn into NetworkPolicies (egress refused); removing the label ends them in the SAME process.
# The shared PostgreSQL, the shared NATS, the real scte35-service, ts-analysis and legacy-core are never touched.
SCR_SCHEMA=scscratch
scr_policies() {
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si8-block-nats, labels: { app.kubernetes.io/name: $SCR } }
spec:
  podSelector: { matchLabels: { si8-block-nats: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { podSelector: { matchExpressions: [ { key: si8-role, operator: NotIn, values: [si8s-nats] } ] } } ]
    - to: [ { namespaceSelector: { matchExpressions: [ { key: kubernetes.io/metadata.name, operator: NotIn, values: [$STG_NS] } ] } } ]
YAML
  local pg_ips ex i
  pg_ips="$(K -n "$DATA_NS" get svc si-pg-rw -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-r -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-ro -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get pods -l cnpg.io/cluster=si-pg -o jsonpath='{range .items[*]}{.status.podIP}{" "}{end}')"
  ex=$(for i in $pg_ips; do echo -n "$i/32 "; done)
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si8-block-pg, labels: { app.kubernetes.io/name: $SCR } }
spec:
  podSelector: { matchLabels: { si8-block-pg: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $(echo $ex | sed 's/ /, /g') ] } } ]
YAML
}
# scr_pod <name> <image> <uid> [svc-target-port] [namespace-fn]   (env/args/mounts via SP_ARGS SP_ENV SP_MOUNTS SP_VOLUMES SP_LABELS SP_RESTART SP_NS)
scr_pod() {
  local name="$1" image="$2" uid="$3" svcport="${4:-}" ns="${SP_NS:-$STG_NS}"
  K -n "$ns" delete pod "$name" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | K -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $name, labels: { app.kubernetes.io/name: $SCR, si8-role: $name${SP_LABELS:+, $SP_LABELS} } }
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
    cat <<YAML | K -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Service
metadata: { name: $name, labels: { app.kubernetes.io/name: $SCR } }
spec: { selector: { si8-role: $name }, ports: [ { port: ${SVC_PORT:-80}, targetPort: $svcport } ] }
YAML
  fi
}
scr_env_sc() { # env block for the scte35-service scratch pods (schema scscratch, scratch NATS)
  cat <<YAML
        - { name: SC_DB_URL, valueFrom: { secretKeyRef: { name: scte35-service-db, key: uri } } }
        - { name: SC_DB_SCHEMA, value: $SCR_SCHEMA }
        - { name: SC_NATS_URL, value: "${SCR_NATS_URL:-nats://si8s-nats:4222}" }
        - { name: SC_LEGACY_URL, value: "http://si8s-legacy" }
        - { name: SC_LEGACY_FALLBACK, value: "${SCR_FALLBACK:-true}" }
        - { name: SC_ANTI_ENTROPY_S, value: "${SCR_AE:-20}" }
        - { name: SC_HTTP_PORT, value: "8080" }${SCR_SC_ENV:-}
YAML
}
scr_wait() { KS wait --for=condition=Ready pod/"$1" --timeout="${2:-120}s" >/dev/null; }
scr_up() {
  scr_down >/dev/null 2>&1
  KS create configmap si8s-scripts --from-file=w_legacy.py="$CDIR/w_legacy.py" >/dev/null && KS label cm si8s-scripts app.kubernetes.io/name=$SCR >/dev/null
  for pvc in si8s-data si8s-natsdata; do
  cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: $pvc, labels: { app.kubernetes.io/name: $SCR } }
spec: { accessModes: [ReadWriteOnce], storageClassName: local-path, resources: { requests: { storage: 1Gi } } }
YAML
  done
  scr_nats_pod || return 1
  scr_policies
  drv d_nats.py nats://si8s-nats:4222 setup | grep -q ok || return 1
  SP_RESTART=Never SP_ARGS='args: ["migrate"]' SP_ENV="$(scr_env_sc)" scr_pod si8s-migrate "$(sc_image)" 10001
  local i; for ((i=0; i<60; i++)); do [[ "$(KS get pod si8s-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] && break; sleep 2; done
  [[ "$(KS get pod si8s-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] || { KS logs si8s-migrate | tail -5; return 1; }
  scr_legacy_pod || return 1
  scr_components || return 1
  sc_ctl "rate?n=${SCR_RATE:-5}" >/dev/null     # the writer starts only after the bridge's first start: every row is inside the bridge window (no pre-window history in the stand-in)
}
scr_legacy_pod() { # the legacy stand-in (root, as legacy-core), RW scratch PVC; the writer starts at rate 0
  SP_ARGS='command: ["python", "/scripts/w_legacy.py", "0"]' SP_MOUNTS='{ name: d, mountPath: /data }, { name: s, mountPath: /scripts }' \
    SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si8s-data } }, { name: s, configMap: { name: si8s-scripts } }' scr_pod si8s-legacy "$(core_image)" 0 8080
  scr_wait si8s-legacy
}
scr_ref_up() { # the reference R: baseline server, no writer, rows loaded by d_parity.py
  SP_ARGS='command: ["python", "/scripts/w_legacy.py", "0"]' SP_MOUNTS='{ name: d, mountPath: /data }, { name: s, mountPath: /scripts }' \
    SP_VOLUMES='{ name: d, emptyDir: {} }, { name: s, configMap: { name: si8s-scripts } }' scr_pod si8s-ref "$(core_image)" 0 8080
  scr_wait si8s-ref
}
scr_nats_pod() {
  SP_ARGS='args: ["-js", "-sd", "/data", "-m", "8222"]' SP_MOUNTS='{ name: d, mountPath: /data }' SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si8s-natsdata } }' SVC_PORT=4222 \
    scr_pod si8s-nats nats:2.15.2-alpine 0 4222
  scr_wait si8s-nats
}
scr_nats_restart() { KS delete pod si8s-nats --wait=true >/dev/null 2>&1; scr_nats_pod && scr_policies; }
scr_components() { # bridge, ingest, api (idempotent re-creation)
  SP_ARGS='args: []' SP_MOUNTS='{ name: d, mountPath: /data, readOnly: true }, { name: t, mountPath: /tmp }' \
    SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si8s-data, readOnly: true } }, { name: t, emptyDir: {} }' \
    SP_ENV="        - { name: BRIDGE_DB, value: /data/streamscope.db }
        - { name: BRIDGE_TABLES, value: scte35 }
        - { name: BRIDGE_NATS_URL, value: nats://si8s-nats:4222 }
        - { name: BRIDGE_KV_BUCKET, value: SI_LEGACY_BRIDGE }
        - { name: BRIDGE_HTTP_PORT, value: \"8080\" }${SCR_BRIDGE_ENV:-}" scr_pod si8s-bridge "$(lb_image)" 10001 8080
  SP_ARGS='args: ["ingest"]' SP_ENV="$(scr_env_sc)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-ingest "$(sc_image)" 10001 8080
  SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_sc)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-api "$(sc_image)" 10001 8080
  scr_wait si8s-bridge && scr_wait si8s-ingest && scr_wait si8s-api
}
scr_ta_up() { # scratch ts-analysis API in the ingest namespace, schema tascratch, legacy = the stand-in, owner = the scratch scte35 API
  SP_NS=$ING_NS SP_RESTART=Never SP_ARGS='args: ["migrate"]' SP_ENV="$(scr_env_ta)" scr_pod si8s-ta-migrate "$(ta_image)" 10001
  local i; for ((i=0; i<60; i++)); do [[ "$(KI get pod si8s-ta-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] && break; sleep 2; done
  [[ "$(KI get pod si8s-ta-migrate -o jsonpath='{.status.phase}')" == Succeeded ]] || { KI logs si8s-ta-migrate | tail -5; return 1; }
  SP_NS=$ING_NS SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_ta)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-ta "$(ta_image)" 10001 8080
  KI wait --for=condition=Ready pod/si8s-ta --timeout=120s >/dev/null
}
scr_env_ta() {
  cat <<YAML
        - { name: TA_DB_URL, valueFrom: { secretKeyRef: { name: ts-analysis-db, key: uri } } }
        - { name: TA_DB_SCHEMA, value: tascratch }
        - { name: TA_LEGACY_URL, value: "http://si8s-legacy.$STG_NS.svc.cluster.local" }
        - { name: TA_NATS_URL, value: "nats://si8s-nats.$STG_NS.svc.cluster.local:4222" }
        - { name: TA_FILES_URL, value: "" }
        - { name: TA_HTTP_PORT, value: "8080" }
        - { name: TA_DB_OWNERS, value: '[{"name":"scte35-service","url":"http://si8s-api.$STG_NS.svc.cluster.local","table":"scte35"}]' }
YAML
}
scr_down() {
  KS delete pod,svc,pvc,cm,networkpolicy -l app.kubernetes.io/name=$SCR --ignore-not-found --wait=true >/dev/null 2>&1
  KI delete pod,svc,cm -l app.kubernetes.io/name=$SCR --ignore-not-found --wait=true >/dev/null 2>&1
  [[ -n "$(KS get pods -l app.kubernetes.io/name=$SCR -o name 2>/dev/null)" ]] && return 1
  # drop the scratch schemas (only these two)
  KS exec -i si8-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['SC_DB_URL'], autocommit=True) as c: c.execute('DROP SCHEMA IF EXISTS scscratch CASCADE')" >/dev/null 2>&1
  return 0
}
sc_ctl() { retry drv d_tool.py http "http://si8s-legacy:80/ctl/$1"; }

# ---- outage helpers --------------------------------------------------------------------------------------------------------------
# NetworkPolicies do not cut ESTABLISHED connections: outage = label (new connections refused) + drop the existing ones
#   nats: restart the SCRATCH nats server pod (state on the PVC); pg: pg_terminate_backend for the pod's client address; legacy down = the stand-in pod is deleted (scr_legacy_pod brings it back).
scr_cut() { # <pod> nats|pg
  KS label pod "$1" "si8-block-$2=true" --overwrite >/dev/null; sleep 5
  if [[ $2 == nats ]]; then scr_nats_restart >/dev/null 2>&1
  elif [[ $2 == pg ]]; then
    local ip; ip=$(KS get pod "$1" -o jsonpath='{.status.podIP}')
    KS exec -i si8-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['SC_DB_URL'], autocommit=True) as c:
    print('terminated', c.execute(\"select count(*) from (select pg_terminate_backend(pid) from pg_stat_activity where client_addr = %s and pid <> pg_backend_pid()) x\", ('$ip',)).fetchone()[0])" 2>&1
  fi
}
scr_restore() { KS label pod "$1" "si8-block-$2-" >/dev/null 2>&1; }
scr_restarts() { KS get pod "$1" -o jsonpath='{.status.containerStatuses[0].restartCount}'; }
scr_caught() { drv d_tool.py caughtup si8s-bridge si8s-api >/dev/null 2>&1; }
scr_wait_caught() { local t="${1:-60}" i; for ((i=0; i<t; i+=2)); do scr_caught && { echo "$i"; return 0; }; sleep 2; done; return 1; }
scr_event_msgs() { drv d_nats.py nats://si8s-nats:4222 subjects 'si.v1.scte35.>' | jq -r '."si.v1.scte35.event" // 0'; }
