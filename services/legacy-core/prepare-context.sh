#!/usr/bin/env bash
# Assemble the legacy-core Kaniko build context from the git baseline commit (never from the
# working tree, and ./src is only read via `git archive`).
# Usage: services/legacy-core/prepare-context.sh [OUT_DIR]   (default: build-context/legacy-core)
set -euo pipefail
BASELINE="${BASELINE:-1eab3b9}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OUT="${1:-$ROOT/build-context/legacy-core}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests config.example.json | tar -x -C "$OUT"
cp "$ROOT/services/legacy-core/Dockerfile" "$OUT/Dockerfile"
echo "$BASELINE" > "$OUT/BASELINE"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"))"
