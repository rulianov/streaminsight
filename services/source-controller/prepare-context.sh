#!/usr/bin/env bash
# Assemble the source-controller Kaniko build context: the service, plus the cycle 12 pod template and variants from deploy/probe-worker
# (the operator renders exactly those files). Usage: services/source-controller/prepare-context.sh [OUT_DIR]   (default: build-context/source-controller)
# Then:  deploy/kaniko/build.sh source-controller build-context/source-controller "$(cat services/source-controller/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/source-controller"
OUT="${1:-$ROOT/build-context/source-controller}"
rm -rf "$OUT"; mkdir -p "$OUT/templates"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$OUT/"
cp "$ROOT/deploy/probe-worker/pod-template.yaml" "$ROOT/deploy/probe-worker/pod-variants.yaml" "$OUT/templates/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "context ready: $OUT (source-controller $(cat "$SVC/VERSION"), template rev $(cat "$OUT"/templates/*.yaml | shasum -a 256 | cut -c1-12))"
