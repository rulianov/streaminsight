#!/usr/bin/env bash
# Assemble the share-service build context: the shared code (pyproject.toml, src, tests) into baseline/, services/share-service
# and the files of the read-only page (services/web-ui/share) into page/.
# Usage: services/share-service/prepare-context.sh [OUT_DIR]   (default: build-context/share-service)
# Then:  deploy/kaniko/build.sh share-service build-context/share-service <tag>      (or: ./si build share-service)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/share-service}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT" tests
si_service "$OUT" share-service Dockerfile pyproject.toml constraints.txt src tests
si_copy "$OUT/.tree" services/web-ui/share
mv "$OUT/.tree/services/web-ui/share" "$OUT/page"; rm -rf "$OUT/.tree"
si_stamp "$OUT"
echo "context ready: $OUT (share-service $VERSION, commit $COMMIT)"
