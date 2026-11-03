#!/usr/bin/env bash
# Assemble the legacy-bridge Kaniko build context (no baseline package needed: stdlib sqlite3 + nats-py).
# Usage: services/legacy-bridge/prepare-context.sh [OUT_DIR]   (default: build-context/legacy-bridge)
# Then:  deploy/kaniko/build.sh legacy-bridge build-context/legacy-bridge "$(cat services/legacy-bridge/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/legacy-bridge"
OUT="${1:-$ROOT/build-context/legacy-bridge}"
rm -rf "$OUT"; mkdir -p "$OUT"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/api" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "context ready: $OUT (legacy-bridge $(cat "$SVC/VERSION"))"
