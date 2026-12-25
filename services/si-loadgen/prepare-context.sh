#!/usr/bin/env bash
# Assemble the si-loadgen build context. This service does not use the shared code.
# Usage: services/si-loadgen/prepare-context.sh [OUT_DIR]   (default: build-context/si-loadgen)
# Then:  deploy/kaniko/build.sh si-loadgen build-context/si-loadgen <tag>      (or: ./si build si-loadgen)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/si-loadgen}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_service "$OUT" si-loadgen Dockerfile pyproject.toml constraints.txt src tests bin
si_stamp "$OUT"
echo "context ready: $OUT (si-loadgen $VERSION, commit $COMMIT)"
