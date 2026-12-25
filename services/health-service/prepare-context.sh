#!/usr/bin/env bash
# Assemble the health-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/health-service.
# Usage: services/health-service/prepare-context.sh [OUT_DIR]   (default: build-context/health-service)
# Then:  deploy/kaniko/build.sh health-service build-context/health-service <tag>      (or: ./si build health-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/health-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" health-service Dockerfile pyproject.toml constraints.txt src tests tools
si_stamp "$OUT"
echo "context ready: $OUT (health-service $VERSION, commit $COMMIT)"
