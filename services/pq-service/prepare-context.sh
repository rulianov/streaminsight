#!/usr/bin/env bash
# Assemble the pq-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/pq-service.
# Usage: services/pq-service/prepare-context.sh [OUT_DIR]   (default: build-context/pq-service)
# Then:  deploy/kaniko/build.sh pq-service build-context/pq-service <tag>      (or: ./si build pq-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/pq-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" pq-service Dockerfile pyproject.toml constraints.txt src tests
si_stamp "$OUT"
echo "context ready: $OUT (pq-service $VERSION, commit $COMMIT)"
