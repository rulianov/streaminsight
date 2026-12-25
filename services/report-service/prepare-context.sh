#!/usr/bin/env bash
# Assemble the report-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/report-service.
# Usage: services/report-service/prepare-context.sh [OUT_DIR]   (default: build-context/report-service)
# Then:  deploy/kaniko/build.sh report-service build-context/report-service <tag>      (or: ./si build report-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/report-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" report-service Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (report-service $VERSION, commit $COMMIT)"
