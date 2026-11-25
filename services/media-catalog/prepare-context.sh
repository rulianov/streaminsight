#!/usr/bin/env bash
# Assemble the media-catalog Kaniko build context. The streamscope package comes from the git baseline commit
# (never from the working tree; ./src is only read via `git archive`), the adapter from services/media-catalog.
# Usage: services/media-catalog/prepare-context.sh [OUT_DIR]   (default: build-context/media-catalog)
# Then:  deploy/kaniko/build.sh media-catalog build-context/media-catalog "$(cat services/media-catalog/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
BASELINE="${BASELINE:-75a61ce}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/media-catalog"
OUT="${1:-$ROOT/build-context/media-catalog}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/api" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), media-catalog $(cat "$SVC/VERSION"))"
