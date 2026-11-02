#!/usr/bin/env bash
# Assemble the web-ui Kaniko build context from the git baseline commit (never from the working tree;
# ./src is only read via `git archive`). app.js and the other static files are copied unchanged.
# Usage: services/web-ui/prepare-context.sh [OUT_DIR]   (default: build-context/web-ui)
set -euo pipefail
BASELINE="${BASELINE:-1eab3b9}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OUT="${1:-$ROOT/build-context/web-ui}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/static"
git -C "$ROOT" archive "$BASELINE" src/streamscope/static | tar -x --strip-components=3 -C "$OUT/static"
cp "$ROOT/services/web-ui/Dockerfile" "$ROOT/services/web-ui/nginx.conf" "$OUT/"
if command -v sha256sum >/dev/null; then SUM=(sha256sum); else SUM=(shasum -a 256); fi
( cd "$OUT/static" && "${SUM[@]}" ./* | sed 's# \./# #' ) > "$OUT/static.sha256"
echo "$BASELINE" > "$OUT/BASELINE"
cat "$OUT/static.sha256"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"))"
