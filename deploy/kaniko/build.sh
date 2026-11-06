#!/usr/bin/env bash
# Build and push an image with Kaniko inside the k3s cluster.
# Usage: deploy/kaniko/build.sh <service> <context-dir> <tag> [--build-arg K=V ...]
#   <context-dir> must contain a Dockerfile (for legacy-core run services/legacy-core/prepare-context.sh first).
#   Pushes <account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>:<tag>
# Env: ACCOUNT_ID (default: from `aws sts get-caller-identity`), KANIKO_IMAGE (override), NAMESPACE,
#      DRY_RUN=1 (render the Job to stdout only), KUBECONFIG (optional: default kubeconfig is used when unset),
#      WAIT_SECONDS (default 1800: how long to wait for the Job to finish).
# Exit status follows the Job (and the image in ECR), not the log stream: `kubectl logs -f` over a flaky link may end
# early with "timed out"/fsnotify messages while the Job still completes.
set -euo pipefail
SERVICE="${1:?service}"; CTX="$(cd "${2:?context dir}" && pwd)"; TAG="${3:?tag}"; shift 3
cd "$(dirname "$0")"
[[ -f "$CTX/Dockerfile" ]] || { echo "no Dockerfile in $CTX" >&2; exit 1; }
source ./kaniko.env
NAMESPACE="${NAMESPACE:-streaminsight-build}"
ACCOUNT_ID="${ACCOUNT_ID:-$(aws sts get-caller-identity --query Account --output text)}"
REG="${ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com"
export SERVICE NAMESPACE
export KANIKO_IMAGE="${KANIKO_IMAGE:-${KANIKO_UPSTREAM}@${KANIKO_DIGEST}}"
export DESTINATION="${REG}/streaminsight/${SERVICE}:${TAG}"
export JOB_NAME="kaniko-${SERVICE}-$(echo "$TAG" | tr 'A-Z._+' 'a-z---' | cut -c1-30)-$(date +%H%M%S)"
JOB_NAME="${JOB_NAME%-}"

extra=""
while [[ $# -gt 0 ]]; do
  case "$1" in --build-arg) extra+="            - --build-arg=$2"$'\n'; shift 2;; *) echo "unknown arg $1" >&2; exit 1;; esac
done
# k3s on Ubuntu 26.04 (kernel 7.0): containerd's default AppArmor profile denies the Kaniko executor signalling its RUN
# children ("failed to execute command: permission denied"). APPARMOR_UNCONFINED=true needs a privileged-PSA
# namespace (NAMESPACE=streaminsight-build); unset it on EKS.
APPARMOR_UNCONFINED="${APPARMOR_UNCONFINED:-true}"
aa=""
[[ "$APPARMOR_UNCONFINED" == "true" ]] && aa=$'          securityContext:\n            appArmorProfile: { type: Unconfined }\n'
render() {
  envsubst '${JOB_NAME} ${SERVICE} ${NAMESPACE} ${KANIKO_IMAGE} ${DESTINATION}' < job.yaml.tmpl |
    EXTRA="$extra" AA="$aa" awk '/# @EXTRA_ARGS@/ { printf "%s", ENVIRON["EXTRA"]; next } /# @APPARMOR@/ { printf "%s", ENVIRON["AA"]; next } { print }'
}
if [[ "${DRY_RUN:-}" == "1" ]]; then render; exit 0; fi

K="kubectl -n $NAMESPACE"
[[ -n "${KUBECONFIG:-}" ]] && K="kubectl --kubeconfig=$KUBECONFIG -n $NAMESPACE"
aws ecr describe-repositories --repository-names "streaminsight/${SERVICE}" --region us-east-1 >/dev/null 2>&1 || \
  aws ecr create-repository --repository-name "streaminsight/${SERVICE}" --image-tag-mutability IMMUTABLE --region us-east-1 >/dev/null
$K apply -f docker-config.yaml >/dev/null
$K get secret kaniko-aws >/dev/null 2>&1 || { echo "Secret kaniko-aws missing: run create-aws-secret.sh" >&2; exit 1; }
render | $K apply -f - >/dev/null
echo "job $JOB_NAME -> $DESTINATION"
POD=""
for _ in $(seq 60); do POD=$($K get pod -l "job-name=$JOB_NAME" -o name 2>/dev/null | head -1 || true); [[ -n "$POD" ]] && break; sleep 2; done
for _ in $(seq 60); do
  phase=$($K get "$POD" -o jsonpath='{.status.initContainerStatuses[0].state.running.startedAt}' 2>/dev/null || true)
  [[ -n "$phase" ]] && break; sleep 2
done
COPYFILE_DISABLE=1 tar -C "$CTX" -cf - . | $K exec -i -c context-receiver "$POD" -- tar -xf - -C /workspace
$K exec -c context-receiver "$POD" -- touch /workspace/.context-done
$K wait --for=condition=Ready "$POD" --timeout=300s >/dev/null 2>&1 || true
$K logs -f "$POD" -c kaniko || echo "log stream ended early (link); checking Job status" >&2
# Decide by Job status, not by the log stream.
deadline=$(( $(date +%s) + ${WAIT_SECONDS:-1800} ))
while :; do
  ok=$($K get "job/$JOB_NAME" -o jsonpath='{.status.succeeded}' 2>/dev/null || true)
  bad=$($K get "job/$JOB_NAME" -o jsonpath='{.status.failed}' 2>/dev/null || true)
  [[ "$ok" == "1" ]] && break
  if [[ -n "$bad" && "$bad" != "0" ]]; then echo "Job $JOB_NAME failed (see: $K logs job/$JOB_NAME -c kaniko)" >&2; exit 1; fi
  [[ $(date +%s) -ge $deadline ]] && { echo "timed out waiting for Job $JOB_NAME" >&2; exit 1; }
  sleep 5
done
digest=$(aws ecr describe-images --repository-name "streaminsight/${SERVICE}" --image-ids "imageTag=${TAG}" --region us-east-1 \
  --query 'imageDetails[0].imageDigest' --output text 2>/dev/null || true)
[[ -n "$digest" && "$digest" != "None" ]] || { echo "Job succeeded but ${DESTINATION} not found in ECR" >&2; exit 1; }
echo "pushed $DESTINATION @ $digest"
