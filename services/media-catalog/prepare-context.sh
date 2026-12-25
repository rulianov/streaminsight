#!/usr/bin/env bash
# Assemble the media-catalog build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/media-catalog.
# Usage: services/media-catalog/prepare-context.sh [OUT_DIR]   (default: build-context/media-catalog)
# Then:  deploy/kaniko/build.sh media-catalog build-context/media-catalog <tag>      (or: ./si build media-catalog)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/media-catalog}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" media-catalog Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (media-catalog $VERSION, commit $COMMIT)"
