#!/usr/bin/env bash
# Assemble the metrics-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/metrics-service.
# Usage: services/metrics-service/prepare-context.sh [OUT_DIR]   (default: build-context/metrics-service)
# Then:  deploy/kaniko/build.sh metrics-service build-context/metrics-service <tag>      (or: ./si build metrics-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/metrics-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" metrics-service Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (metrics-service $VERSION, commit $COMMIT)"
