#!/usr/bin/env bash
# Assemble the media-batch build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/media-batch.
# Usage: services/media-batch/prepare-context.sh [OUT_DIR]   (default: build-context/media-batch)
# Then:  deploy/kaniko/build.sh media-batch build-context/media-batch <tag>      (or: ./si build media-batch)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/media-batch}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" media-batch Dockerfile pyproject.toml constraints.txt src tests
si_stamp "$OUT"
echo "context ready: $OUT (media-batch $VERSION, commit $COMMIT)"
