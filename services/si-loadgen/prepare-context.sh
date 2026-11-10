#!/usr/bin/env bash
# Assemble the si-loadgen Kaniko build context (no baseline needed: nothing from ./src is used).
# Usage: services/si-loadgen/prepare-context.sh [OUT_DIR]   (default: build-context/si-loadgen)
# Then:  deploy/kaniko/build.sh si-loadgen build-context/si-loadgen "$(cat services/si-loadgen/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/si-loadgen"
OUT="${1:-$ROOT/build-context/si-loadgen}"
rm -rf "$OUT"; mkdir -p "$OUT"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/bin" "$SVC/tests" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "context ready: $OUT (si-loadgen $(cat "$SVC/VERSION"))"
