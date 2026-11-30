#!/usr/bin/env bash
# Assemble the health-service Kaniko build context. The streamscope package comes from the git baseline commit
# (never from the working tree; ./src is only read via `git archive`), the adapter from services/health-service.
# Usage: services/health-service/prepare-context.sh [OUT_DIR]   (default: build-context/health-service)
# Then:  deploy/kaniko/build.sh health-service build-context/health-service "$(cat services/health-service/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
BASELINE="${BASELINE:-c3b631c}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/health-service"
OUT="${1:-$ROOT/build-context/health-service}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/tools" "$OUT/"      # tools/: tests/test_vendored.py needs vendor_health.py in the image (D-3); every path is tracked in git (D-2)
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), health-service $(cat "$SVC/VERSION"))"
