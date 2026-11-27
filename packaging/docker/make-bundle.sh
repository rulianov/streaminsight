#!/usr/bin/env bash
# Build the offline customer bundle on a Docker host (docs/design/cycle31-monolith-docker.md 3.5):
#   streaminsight-docker-<tag>.tar.gz = image.tar.gz (docker save), compose.yaml, env.example, si-docker.sh, host/, upload-servers/,
#   tag.txt, image-id.txt, README.md, SHA256SUMS.   si-docker.sh install --bundle <dir> loads it and verifies image-id.txt.
# Usage: [DRY_RUN=1] packaging/docker/make-bundle.sh <tag> [out-dir]
#   Needs: docker with access to the registry (aws ecr get-login-password | docker login ... first; the token is never read here).
# Never run on the lab or the k3s node; no credential is printed or stored.
set -euo pipefail
TAG="${1:?tag, e.g. 0.20.2-abc1234}"; OUT="${2:-$PWD}"
HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${SI_IMAGE:-123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/streamscope}"
NAME="streaminsight-docker-${TAG}"; STAGE_ROOT="$(mktemp -d)"; STAGE="$STAGE_ROOT/$NAME"
trap 'rm -rf "$STAGE_ROOT"' EXIT   # the staging copy of the image tarball is not needed after the bundle is written
run() { if [[ "${DRY_RUN:-}" == "1" ]]; then printf '+'; printf ' %q' "$@"; echo; else "$@"; fi; }
run mkdir -p "$STAGE/host"
if [[ "${DRY_RUN:-}" != "1" ]] && docker image inspect "$IMAGE:$TAG" >/dev/null 2>&1; then echo "image $IMAGE:$TAG present locally: not pulling"; else run docker pull "$IMAGE:$TAG"; fi
if [[ "${DRY_RUN:-}" == "1" ]]; then echo "+ docker save $IMAGE:$TAG | gzip > $STAGE/image.tar.gz"; else docker save "$IMAGE:$TAG" | gzip -n > "$STAGE/image.tar.gz"; fi
if [[ "${DRY_RUN:-}" != "1" ]]; then
  docker image inspect --format '{{.Id}}' "$IMAGE:$TAG" > "$STAGE/image-id.txt"; echo "$TAG" > "$STAGE/tag.txt"
fi
run cp "$HERE/compose.yaml" "$HERE/env.example" "$HERE/si-docker.sh" "$HERE/README.md" "$STAGE/"
run cp "$HERE/host/90-streamscope.conf" "$HERE/host/daemon.json" "$STAGE/host/"
run cp -R "$HERE/../upload-servers" "$STAGE/upload-servers"
if [[ "${DRY_RUN:-}" != "1" ]]; then
  (cd "$STAGE" && find . -type f ! -name SHA256SUMS | sort | xargs sha256sum > SHA256SUMS)
  tar -C "$(dirname "$STAGE")" -czf "$OUT/$NAME.tar.gz" "$NAME"
  echo "bundle: $OUT/$NAME.tar.gz"
else
  echo "+ (cd $STAGE && sha256sum of every file > SHA256SUMS); tar -czf $OUT/$NAME.tar.gz"
fi
