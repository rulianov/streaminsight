#!/usr/bin/env bash
# Assemble the legacy-core build context (the whole application; used only by the retired migration profile).
# Usage: services/legacy-core/prepare-context.sh [OUT_DIR]   (default: build-context/legacy-core)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/legacy-core}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_copy "$OUT" pyproject.toml src tests config.example.json
si_service "$OUT" legacy-core Dockerfile
si_stamp "$OUT"
echo "context ready: $OUT (legacy-core $VERSION, commit $COMMIT)"
