#!/usr/bin/env bash
# Assemble the legacy-bridge build context. This service does not use the shared code.
# Usage: services/legacy-bridge/prepare-context.sh [OUT_DIR]   (default: build-context/legacy-bridge)
# Then:  deploy/kaniko/build.sh legacy-bridge build-context/legacy-bridge <tag>      (or: ./si build legacy-bridge)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/legacy-bridge}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_service "$OUT" legacy-bridge Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (legacy-bridge $VERSION, commit $COMMIT)"
