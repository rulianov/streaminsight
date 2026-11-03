#!/usr/bin/env bash
# Sourced by the cycle 5 (media-catalog + Step A) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# L = legacy-core Service, P = media-catalog-api Service (both reached from the in-cluster tools pod; port-forwards truncate bulk transfers),
# G = the gateway (GATEWAY_URL, http://192.0.2.105, also reached from the tools pod via the traefik Service for bulk traffic).
# Optional env: GATEWAY_URL  ING_NS  HELM_RELEASE (media-catalog)  NODE_SSH  KEEP_MEDIA=1
# SAFETY: everything runs against the STAGING cluster. The production monolith (192.0.2.159) is never contacted. Writes only go to the staging
# legacy-core / media-catalog for files named si5-* (and live buffer/record captures taken on staging, tracked in a manifest). 99-cleanup.sh removes them.
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
HELM_RELEASE="${HELM_RELEASE:-media-catalog}"
LSVC=http://legacy-core.$ING_NS.svc.cluster.local
PSVC=http://media-catalog-api.$ING_NS.svc.cluster.local
GSVC=http://traefik.kube-system.svc.cluster.local
UP=/var/lib/streamscope/uploads; CAPS=/var/lib/streamscope/captures
MANIFEST=$CAPS/.si5-manifest
case "$GATEWAY_URL $LSVC $PSVC" in *192.0.2.159*) echo "refusing to run: production address in a target URL" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$ING_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
node() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }
img_of() { KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
cat_pods() { KI get pods -l app.kubernetes.io/name=media-catalog,app.kubernetes.io/component=api --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | sort; }
# kubectl exec streams over the workstation link die now and then; run the long-running work inside pods and retry short reads
kx() { local i out rc; for i in 1 2 3; do out=$(KI exec "$@" 2>/dev/null); rc=$?; (( rc == 0 )) && { printf '%s\n' "$out"; return 0; }; sleep 1; done; return $rc; }
LX() { KI exec deploy/legacy-core -c legacy-core -- "$@"; }       # run in the legacy-core pod (root; creates files like real captures)

# ---- tools pod: the catalog image running sleep (python client, no mounts) ---------------------------------------------------------
TOOLS=ct5-tools
tools_start() {
  KI get pod "$TOOLS" >/dev/null 2>&1 && return 0
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $TOOLS, labels: { app.kubernetes.io/name: ct5-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $(img_of)
      command: ["sleep", "21600"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: tmp, emptyDir: { sizeLimit: 256Mi } } ]
YAML
  KI wait --for=condition=Ready pod/"$TOOLS" --timeout=120s >/dev/null
}
tools_stop() { KI delete pod "$TOOLS" --ignore-not-found --wait=false >/dev/null 2>&1; }
# T <script.py> args... : run a script of this directory in the tools pod (stdin); output on stdout
T() { local s="$1"; shift; KI exec -i "$TOOLS" -- python - "$@" < "$CDIR/$s"; }
# Tb <script.py> args... : same, with retries (read-only work)
Tb() { local s="$1" i out rc; shift; for i in 1 2 3; do out=$(T "$s" "$@" 2>&1); rc=$?; (( rc == 0 || rc == 1 )) && { printf '%s\n' "$out"; return $rc; }; sleep 2; done; printf '%s\n' "$out"; return $rc; }
# count PASS/FAIL lines printed by a python script
absorb() { local line; while IFS= read -r line; do case "$line" in PASS:*) ok "${line#PASS: }";; FAIL:*) bad "${line#FAIL: }";; *) echo "  $line";; esac; done; }

# ---- media helpers ---------------------------------------------------------------------------------------------------------------
# mk_ts <path> <packets>: a TS-like file (188-byte packets, 0x47 sync, PID 0x100, incrementing continuity) created from the legacy-core pod
mk_ts() { LX python -c "
import sys
p,n=sys.argv[1],int(sys.argv[2])
with open(p,'wb') as f:
    for i in range(n):
        f.write(bytes([0x47,0x01,0x00,0x10|(i&15)])+bytes([i&255])*184)
" "$1" "$2"; }
track_file() { LX sh -c "echo '$1' >> $MANIFEST"; }
live_pods_ready() { KI get pods -l app.kubernetes.io/name=media-catalog -o jsonpath='{range .items[*]}{.status.containerStatuses[0].ready}{" "}{.status.containerStatuses[0].restartCount}{"\n"}{end}'; }
denials() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\"" | grep -v "comm=\"coredns\"" | grep -vc "signal=urg"' 2>/dev/null; }
helm_chart_args() { echo "$ROOT/deploy/media-catalog"; }
trap 'true' EXIT
