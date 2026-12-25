#!/usr/bin/env bash
# Assemble the probe-gateway build context: the shared code (pyproject.toml, src, tests) into baseline/, and services/probe-gateway.
# Usage: services/probe-gateway/prepare-context.sh [OUT_DIR]   (default: build-context/probe-gateway)
# Then:  deploy/kaniko/build.sh probe-gateway build-context/probe-gateway <tag>      (or: ./si build probe-gateway)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/probe-gateway}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" probe-gateway Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (probe-gateway $VERSION, commit $COMMIT)"
