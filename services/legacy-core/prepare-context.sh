#!/usr/bin/env bash
# Assemble the legacy-core Kaniko build context from the git baseline commit (never from the
# working tree, and ./src is only read via `git archive`).
# Usage: [BASELINE=<commit>] services/legacy-core/prepare-context.sh [OUT_DIR]   (default OUT: build-context/legacy-core)
# BASELINE defaults to HEAD: the monolith 0.14.1 (UI theme and icon) exists only from the ui-theme-icon commit on;
# pass BASELINE=1eab3b9 to rebuild the old 0.14.0 image. The resolved short sha goes into the image label.
set -euo pipefail
BASELINE="${BASELINE:-HEAD}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OUT="${1:-$ROOT/build-context/legacy-core}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
BASELINE="$(git -C "$ROOT" rev-parse --short=7 "${BASELINE}^{commit}")"
rm -rf "$OUT"; mkdir -p "$OUT"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src tests config.example.json | tar -x -C "$OUT"
sed "s/^ARG BASELINE=.*/ARG BASELINE=$BASELINE/" "$ROOT/services/legacy-core/Dockerfile" > "$OUT/Dockerfile"
echo "$BASELINE" > "$OUT/BASELINE"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"))"
