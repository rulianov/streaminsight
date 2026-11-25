#!/usr/bin/env bash
# Assemble the Kaniko build context of the monolith image from a git commit (never from the working tree; ./src is only
# read through `git archive`). Mirrors services/legacy-core/prepare-context.sh.
# Usage: [COMMIT=HEAD] packaging/docker/prepare-context.sh [OUT_DIR]     (default OUT: build-context/streamscope)
# Writes OUT/{pyproject.toml,src,tests,constraints.txt,si-healthcheck,Dockerfile} and OUT/VERSION = <pyproject version>-<sha7>,
# the immutable image tag (same scheme as the microservice images).
set -euo pipefail
COMMIT="${COMMIT:-HEAD}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(git -C "$HERE" rev-parse --show-toplevel)"
OUT="${1:-$ROOT/build-context/streamscope}"
git -C "$ROOT" cat-file -e "${COMMIT}^{commit}" || { echo "commit $COMMIT not found" >&2; exit 1; }
SHA="$(git -C "$ROOT" rev-parse --short=7 "${COMMIT}^{commit}")"
VER="$(git -C "$ROOT" show "${SHA}:pyproject.toml" | sed -n 's/^version *= *"\([^"]*\)".*/\1/p' | head -1)"
[[ -n "$VER" ]] || { echo "cannot read version from pyproject.toml at $SHA" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT"
git -C "$ROOT" archive "$SHA" pyproject.toml src tests packaging/upload-servers | tar -x -C "$OUT"
cp "$HERE/constraints.txt" "$HERE/si-healthcheck" "$HERE/selftest.py" "$HERE/Dockerfile" "$OUT/"
echo "${VER}-${SHA}" > "$OUT/VERSION"
echo "context ready: $OUT (tag ${VER}-${SHA})"
