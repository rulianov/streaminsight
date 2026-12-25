#!/usr/bin/env bash
# Assemble the node-agent build context. This service does not use the shared code.
# Usage: services/node-agent/prepare-context.sh [OUT_DIR]   (default: build-context/node-agent)
# Then:  deploy/kaniko/build.sh node-agent build-context/node-agent <tag>      (or: ./si build node-agent)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/node-agent}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_service "$OUT" node-agent Dockerfile pyproject.toml constraints.txt src tests api
si_stamp "$OUT"
echo "context ready: $OUT (node-agent $VERSION, commit $COMMIT)"
