#!/usr/bin/env bash
# Install (or refresh) everything the gates need in si-c15-scratch: the stub owners, the driver pod, the scratch KV buckets and the scratch release.
#   HS_IMAGE=<ecr>/streaminsight/health-service:<tag>   (required)   tests/cycle15/scratch.sh
# The DB Secret is COPIED from the ingest namespace into the scratch namespace (never printed). The scratch release uses its own schema (hs15scratch) in the same database.
source "$(dirname "$0")/common.sh"
: "${HS_IMAGE:?set HS_IMAGE to the health-service image (repository:tag)}"
REPO="${HS_IMAGE%:*}"; TAG="${HS_IMAGE##*:}"
K get ns "$SCR" >/dev/null 2>&1 || K create ns "$SCR" >/dev/null
K label ns "$SCR" streaminsight.io/fixture=cycle15-scratch pod-security.kubernetes.io/enforce=baseline --overwrite >/dev/null
check "DB secret copied into $SCR" bash -c "kubectl -n $ING get secret health-service-db -o json | jq 'del(.metadata.namespace,.metadata.resourceVersion,.metadata.uid,.metadata.creationTimestamp,.metadata.ownerReferences,.metadata.managedFields)' | kubectl -n $SCR apply -f - >/dev/null"
KC create configmap si15-lib --from-file=lib15.py="$CDIR/lib15.py" --dry-run=client -o yaml | KC apply -f - >/dev/null
cat <<YAML | KC apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si15-drv, namespace: $SCR, labels: { app: si15-drv, streaminsight.io/fixture: cycle15-scratch, streaminsight.io/health-client: "true" } }
spec:
  automountServiceAccountToken: false
  securityContext: { runAsNonRoot: true, runAsUser: 10001, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: drv
      image: $HS_IMAGE
      command: ["sleep", "infinity"]
      workingDir: /opt/health-service
      env:
        - { name: NATS_URL, value: "nats://nats.$DATA_NS.svc:4222" }
        - { name: HS_URL, value: "http://$REL.$SCR.svc" }
        - { name: MAIN_URL, value: "http://$MAIN.$ING.svc" }
        - { name: LEGACY_URL, value: "http://legacy-core.$ING.svc" }
        - { name: STUBS_URL, value: "http://si15-stubs.$SCR.svc:8080" }
        - { name: KV_NODE, value: NODE_STATE_C15 }
        - { name: KV_STATE, value: SOURCE_STATE_C15 }
        - { name: HS_DB_SCHEMA, value: hs15scratch }
        - { name: HS_DB_URL, valueFrom: { secretKeyRef: { name: health-service-db, key: uri } } }
      securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 50m, memory: 128Mi }, limits: { memory: 512Mi } }
---
apiVersion: v1
kind: Pod
metadata: { name: si15-stubs, namespace: $SCR, labels: { app: si15-stubs, streaminsight.io/fixture: cycle15-scratch } }
spec:
  automountServiceAccountToken: false
  securityContext: { runAsNonRoot: true, runAsUser: 10001, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: stubs
      image: $HS_IMAGE
      command: ["sh", "-c", "sleep 3; exec python - serve-stubs port=8080 < /opt/si15/lib15.py"]
      volumeMounts: [ { name: lib, mountPath: /opt/si15 } ]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 256Mi } }
  volumes: [ { name: lib, configMap: { name: si15-lib } } ]
---
apiVersion: v1
kind: Service
metadata: { name: si15-stubs, namespace: $SCR }
spec: { selector: { app: si15-stubs }, ports: [ { port: 8080, targetPort: 8080 } ] }
YAML
wait_for 120 "driver pod" bash -c "kubectl -n $SCR get pod si15-drv -o jsonpath='{.status.phase}' | grep -q Running"
drv kv-create | tail -1
helm upgrade --install "$REL" "$ROOT/deploy/health-service" -n "$SCR" -f "$CDIR/scratch-values.yaml" --set "image.repository=$REPO" --set "image.tag=$TAG" --wait --timeout 5m >/dev/null
check "scratch release has 2 ready pods" bash -c "[[ \$(kubectl -n $SCR get deploy $REL -o jsonpath='{.status.readyReplicas}') == 2 ]]"
wait_for 60 "a leader" test -n "$(leader)"
echo "leader: $(leader)"
finish
