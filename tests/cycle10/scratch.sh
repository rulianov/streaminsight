#!/usr/bin/env bash
# Install (or refresh) everything the gates need in si-c10-scratch: the mock webhook, the driver pod, the scratch KV buckets and the scratch release.
#   NT_IMAGE=<ecr>/streaminsight/notification-service:<tag>   (required)   tests/cycle10/scratch.sh
# The DB Secret is COPIED from staging into the scratch namespace (never printed). The webhook Secret of the scratch release is its own (si-notify-webhooks-c10, created empty by the chart).
source "$(dirname "$0")/common.sh"
: "${NT_IMAGE:?set NT_IMAGE to the notification-service image (repository:tag)}"
REPO="${NT_IMAGE%:*}"; TAG="${NT_IMAGE##*:}"
K get ns "$SCR" >/dev/null 2>&1 || K create ns "$SCR" >/dev/null
K label ns "$SCR" streaminsight.io/fixture=cycle10-scratch pod-security.kubernetes.io/enforce=baseline --overwrite >/dev/null
check "DB secret copied into $SCR" bash -c "kubectl -n $STG get secret notify-service-db -o json | jq 'del(.metadata.namespace,.metadata.resourceVersion,.metadata.uid,.metadata.creationTimestamp,.metadata.ownerReferences,.metadata.managedFields)' | kubectl -n $SCR apply -f - >/dev/null"
KC create configmap mock-webhook-src --from-file=server.py="$CDIR/mock-webhook/server.py" --dry-run=client -o yaml | KC apply -f - >/dev/null
IMAGE="$NT_IMAGE" envsubst < "$CDIR/mock-webhook/mock-webhook.yaml" | KC apply -f - >/dev/null
cat <<YAML | KC apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si10-drv, namespace: $SCR, labels: { app: si10-drv, streaminsight.io/fixture: cycle10-scratch } }
spec:
  automountServiceAccountToken: false
  securityContext: { runAsNonRoot: true, runAsUser: 10001, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: drv
      image: $NT_IMAGE
      command: ["sleep", "infinity"]
      env:
        - { name: NATS_URL, value: "nats://nats.$DATA_NS.svc:4222" }
        - { name: SVC_URL, value: "http://$REL.$SCR.svc" }
        - { name: MOCK_URL, value: "http://mock-webhook.$SCR.svc:8080" }
        - { name: KV_STATE, value: SOURCE_STATE_C10 }
        - { name: KV_BRIDGE, value: SI_LEGACY_BRIDGE_C10 }
        - { name: NT_DB_SCHEMA, value: c10scratch }
        - { name: NT_DB_URL, valueFrom: { secretKeyRef: { name: notify-service-db, key: uri } } }
      securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 50m, memory: 128Mi }, limits: { memory: 512Mi } }
YAML
wait_for 120 "driver pod" bash -c "kubectl -n $SCR get pod si10-drv -o jsonpath='{.status.phase}' | grep -q Running"
wait_for 120 "mock pod" bash -c "kubectl -n $SCR get pod mock-webhook -o jsonpath='{.status.phase}' | grep -q Running"
drv kv-create | tail -1
helm upgrade --install "$REL" "$ROOT/deploy/notification-service" -n "$SCR" -f "$CDIR/scratch-values.yaml" --set "image.repository=$REPO" --set "image.tag=$TAG" --wait --timeout 5m >/dev/null
check "scratch release has 2 ready pods" bash -c "[[ \$(kubectl -n $SCR get deploy $REL -o jsonpath='{.status.readyReplicas}') == 2 ]]"
wait_for 60 "a leader" test -n "$(leader)"
echo "leader: $(leader)"
finish
