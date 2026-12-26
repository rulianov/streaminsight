#!/usr/bin/env bash
# Assemble the web-ui build context: src/streamscope/static, copied unchanged, on nginx.
# Usage: services/web-ui/prepare-context.sh [OUT_DIR]   (default: build-context/web-ui)
# Then:  deploy/kaniko/build.sh web-ui build-context/web-ui <tag>      (or: ./si build web-ui)
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/web-ui}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_copy "$OUT/.tree" src/streamscope/static
mv "$OUT/.tree/src/streamscope/static" "$OUT/static"; rm -rf "$OUT/.tree"
si_service "$OUT" web-ui Dockerfile nginx.conf
if command -v sha256sum >/dev/null; then SUM=(sha256sum); else SUM=(shasum -a 256); fi
( cd "$OUT/static" && find . -type f | LC_ALL=C sort | xargs "${SUM[@]}" | sed 's# \./# #' ) > "$OUT/static.sha256"
si_stamp "$OUT"
cat "$OUT/static.sha256"
echo "context ready: $OUT (web-ui $VERSION, commit $COMMIT)"
