#!/usr/bin/env bash
# Kaniko build recipe for the monolith image and its FFmpeg scratch image. Thin wrapper over deploy/kaniko/build.sh
# (same Job template, ECR login, immutable tags, Job-status based exit code); nothing under deploy/kaniko is edited.
# Runs in the k3s cluster (CLAUDE.md: never docker build locally); use KUBECONFIG=<path>, never print it.
#
#   packaging/docker/kaniko/build.sh ffmpeg-static <dir-with-ff.tar.xz+SHA256-copy-of-ffmpeg-static> [tag]
#       default tag 9.0.2-39-20261030 -> <acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/ffmpeg-static:<tag>
#   BASE_IMAGE=<si-media-base@sha256:...> FFMPEG_MTIME=<epoch> [FFMPEG_TAG=9.0.2-39-20261030] [COMMIT=<commit>, default: working tree] \
#       packaging/docker/kaniko/build.sh streamscope [context-out-dir]
#       prepares the context (prepare-context.sh) and pushes streaminsight/streamscope:<version>-<commit7>
# DRY_RUN=1 renders the Job to stdout and pushes nothing. ACCOUNT_ID defaults to the aws profile's account.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
KANIKO="$ROOT/deploy/kaniko/build.sh"
WHAT="${1:?ffmpeg-static | streamscope}"; shift || true
FFMPEG_TAG="${FFMPEG_TAG:-9.0.2-39-20261030}"
case "$WHAT" in
  ffmpeg-static)
    CTX="${1:?context dir holding ff.tar.xz and SHA256}"; TAG="${2:-$FFMPEG_TAG}"
    [[ -f "$CTX/ff.tar.xz" && -f "$CTX/SHA256" ]] || { echo "$CTX needs ff.tar.xz and SHA256" >&2; exit 1; }
    cp "$ROOT/packaging/docker/ffmpeg-static/Dockerfile" "$CTX/Dockerfile"
    exec "$KANIKO" ffmpeg-static "$CTX" "$TAG"
    ;;
  streamscope)
    : "${BASE_IMAGE:?BASE_IMAGE=<si-media-base pinned by digest>}"
    : "${FFMPEG_MTIME:?FFMPEG_MTIME=<mtime of /usr/local/bin/ffmpeg on the native install, epoch seconds>}"
    ACCOUNT_ID="${ACCOUNT_ID:-$(aws sts get-caller-identity --query Account --output text)}"; export ACCOUNT_ID
    REG="${ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com"
    CTX="${1:-$ROOT/build-context/streamscope}"
    "$ROOT/packaging/docker/prepare-context.sh" "$CTX"
    TAG="$(cat "$CTX/VERSION")"; SHA="$(cat "$CTX/COMMIT")"; VER="${TAG%%-*}"
    exec "$KANIKO" streamscope "$CTX" "$TAG" \
      --build-arg "BASE_IMAGE=$BASE_IMAGE" \
      --build-arg "FFMPEG_IMAGE=${REG}/streaminsight/ffmpeg-static:${FFMPEG_TAG}" \
      --build-arg "FFMPEG_MTIME=$FFMPEG_MTIME" \
      --build-arg "VERSION=$VER" --build-arg "COMMIT=$SHA" \
      --build-arg "BASE_DIGEST=${BASE_IMAGE##*@}"
    ;;
  *) echo "usage: $0 ffmpeg-static|streamscope ..." >&2; exit 2;;
esac
