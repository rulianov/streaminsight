#!/usr/bin/env bash
# Assemble the node-agent Kaniko build context (no baseline needed). Usage: services/node-agent/prepare-context.sh [OUT_DIR]   (default: build-context/node-agent)
# Then:  deploy/kaniko/build.sh node-agent build-context/node-agent "$(cat services/node-agent/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/node-agent"
OUT="${1:-$ROOT/build-context/node-agent}"
rm -rf "$OUT"; mkdir -p "$OUT"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/api" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "context ready: $OUT (node-agent $(cat "$SVC/VERSION"))"
