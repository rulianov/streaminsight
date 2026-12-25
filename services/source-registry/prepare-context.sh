#!/usr/bin/env bash
# Assemble the source-registry build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/source-registry.
# Usage: services/source-registry/prepare-context.sh [OUT_DIR]   (default: build-context/source-registry)
# Then:  deploy/kaniko/build.sh source-registry build-context/source-registry <tag>      (or: ./si build source-registry)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/source-registry}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" source-registry Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (source-registry $VERSION, commit $COMMIT)"
