#!/usr/bin/env bash
# Assemble the pq-service Kaniko build context. The streamscope package comes from the git baseline commit
# (never from the working tree; ./src is only read via `git archive`), the adapter from services/pq-service.
# Usage: services/pq-service/prepare-context.sh [OUT_DIR]   (default: build-context/pq-service)
set -euo pipefail
BASELINE="${BASELINE:-f3b076c}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/pq-service"
OUT="${1:-$ROOT/build-context/pq-service}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), pq-service $(cat "$SVC/VERSION"))"
