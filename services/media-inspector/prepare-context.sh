#!/usr/bin/env bash
# Assemble the media-inspector build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/media-inspector.
# Usage: services/media-inspector/prepare-context.sh [OUT_DIR]   (default: build-context/media-inspector)
# Then:  deploy/kaniko/build.sh media-inspector build-context/media-inspector <tag>      (or: ./si build media-inspector)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/media-inspector}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" media-inspector Dockerfile pyproject.toml constraints.txt src tests
si_stamp "$OUT"
echo "context ready: $OUT (media-inspector $VERSION, commit $COMMIT)"
