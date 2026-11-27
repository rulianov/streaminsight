#!/usr/bin/env bash
# Assemble the report-service Kaniko build context. The streamscope package comes from the git baseline commit
# (never from the working tree; ./src is only read via `git archive`), the adapter from services/report-service.
# The baseline must contain streamscope/reporting (cycle 22, main c3edee3 or later). Its value is set by the main session at merge
# (TBD-main, docs/design/cycle22-services.md); until then pass it: BASELINE=<commit> services/report-service/prepare-context.sh
# Usage: services/report-service/prepare-context.sh [OUT_DIR]   (default: build-context/report-service)
# Then:  deploy/kaniko/build.sh report-service build-context/report-service "$(cat services/report-service/VERSION)-$(git rev-parse --short=7 HEAD)"
set -euo pipefail
BASELINE="${BASELINE:-d8d1c6d}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/report-service"
OUT="${1:-$ROOT/build-context/report-service}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" 2>/dev/null || { echo "baseline $BASELINE not found (set BASELINE=<commit>, see docs/design/cycle22-services.md)" >&2; exit 1; }
git -C "$ROOT" cat-file -e "${BASELINE}:src/streamscope/reporting/api.py" || { echo "baseline $BASELINE has no streamscope/reporting (needs c3edee3 or later)" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$SVC/api" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), report-service $(cat "$SVC/VERSION"))"
