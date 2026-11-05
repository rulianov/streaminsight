#!/usr/bin/env bash
# U gate: the probe-worker unit/wire/runtime tests (services/probe-worker/tests, 130 tests) run inside the DEPLOYED probe-worker image (Python 3.12.16, installed package, baseline streamscope)
# in a scratch pod `si12-unit` (non-root, AppArmor Unconfined like the probes: containerd's default AppArmor profile denies the SIGKILL that test_runtime sends to the receiver child).
source "$(dirname "$0")/common.sh"
IMG=$(probe_image)
KI delete pod si12-unit --ignore-not-found --wait=true >/dev/null
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si12-unit, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault }, appArmorProfile: { type: Unconfined } }
  containers:
    - name: c
      image: $IMG
      command: ["sleep", "3600"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 200m, memory: 256Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: work, mountPath: /work } ]
  volumes: [ { name: work, emptyDir: {} } ]
YAML
KI wait --for=condition=Ready pod/si12-unit --timeout=120s >/dev/null || { bad "unit pod"; finish; exit 1; }
tar czf - -C "$ROOT/services/probe-worker" tests api 2>/dev/null | KI exec -i si12-unit -- sh -c 'mkdir -p /work/pw && tar xzf - -C /work/pw 2>/dev/null'
out=$(KI exec si12-unit -- sh -c 'cd /work/pw && PYTHONDONTWRITEBYTECODE=1 python -W ignore -m unittest discover -s tests -t . 2>&1 | tail -25')
echo "$out" | tail -8 | sed 's/^/  /'
if echo "$out" | grep -q '^OK'; then ok "probe-worker unit tests pass in the image ($(echo "$out" | grep -o 'Ran [0-9]* tests'), $(echo "$out" | grep -o 'skipped=[0-9]*'))"; else bad "probe-worker unit tests in the image"; fi
KI delete pod si12-unit --wait=false >/dev/null
finish
