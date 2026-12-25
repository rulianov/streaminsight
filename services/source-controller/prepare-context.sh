#!/usr/bin/env bash
# Assemble the source-controller build context: the service, plus the pod template and variants from deploy/probe-worker
# (the operator renders exactly those files). This service does not use the shared code.
# Usage: services/source-controller/prepare-context.sh [OUT_DIR]   (default: build-context/source-controller)
# Then:  deploy/kaniko/build.sh source-controller build-context/source-controller <tag>      (or: ./si build source-controller)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/source-controller}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_service "$OUT" source-controller Dockerfile pyproject.toml constraints.txt src tests
mkdir -p "$OUT/templates"
cp "$ROOT/deploy/probe-worker/pod-template.yaml" "$ROOT/deploy/probe-worker/pod-variants.yaml" "$OUT/templates/"
si_stamp "$OUT"
echo "context ready: $OUT (source-controller $VERSION, commit $COMMIT)"
