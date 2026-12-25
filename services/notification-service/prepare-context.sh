#!/usr/bin/env bash
# Assemble the notification-service build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/notification-service.
# Usage: services/notification-service/prepare-context.sh [OUT_DIR]   (default: build-context/notification-service)
# Then:  deploy/kaniko/build.sh notification-service build-context/notification-service <tag>      (or: ./si build notification-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/notification-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" notification-service Dockerfile pyproject.toml constraints.txt src tests api tools
si_stamp "$OUT"
echo "context ready: $OUT (notification-service $VERSION, commit $COMMIT)"
