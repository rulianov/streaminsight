#!/usr/bin/env bash
# Assemble the scte35-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/scte35-service.
# Usage: services/scte35-service/prepare-context.sh [OUT_DIR]   (default: build-context/scte35-service)
# Then:  deploy/kaniko/build.sh scte35-service build-context/scte35-service <tag>      (or: ./si build scte35-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/scte35-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" scte35-service Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (scte35-service $VERSION, commit $COMMIT)"
