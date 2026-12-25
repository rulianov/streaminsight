#!/usr/bin/env bash
# Assemble the ts-analysis build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/ts-analysis.
# Usage: services/ts-analysis/prepare-context.sh [OUT_DIR]   (default: build-context/ts-analysis)
# Then:  deploy/kaniko/build.sh ts-analysis build-context/ts-analysis <tag>      (or: ./si build ts-analysis)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/ts-analysis}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" ts-analysis Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (ts-analysis $VERSION, commit $COMMIT)"
