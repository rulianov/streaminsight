#!/usr/bin/env bash
# Assemble the source-registry Kaniko build context. The streamscope package comes from the git baseline commit
# (never from the working tree; ./src is only read via `git archive`), the adapter from services/source-registry.
# Usage: services/source-registry/prepare-context.sh [OUT_DIR]   (default: build-context/source-registry)
# Then:  deploy/kaniko/build.sh source-registry build-context/source-registry "$(cat services/source-registry/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
BASELINE="${BASELINE:-76def3f}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/source-registry"
OUT="${1:-$ROOT/build-context/source-registry}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/api" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), source-registry $(cat "$SVC/VERSION"))"
