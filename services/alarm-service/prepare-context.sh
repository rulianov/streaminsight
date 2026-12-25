#!/usr/bin/env bash
# Assemble the alarm-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/alarm-service.
# Usage: services/alarm-service/prepare-context.sh [OUT_DIR]   (default: build-context/alarm-service)
# Then:  deploy/kaniko/build.sh alarm-service build-context/alarm-service <tag>      (or: ./si build alarm-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/alarm-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" alarm-service Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (alarm-service $VERSION, commit $COMMIT)"
