#!/usr/bin/env bash
# Assemble the web-ui Kaniko build context from the git baseline commit (never from the working tree;
# ./src is only read via `git archive`). app.js and the other static files are copied unchanged.
# Usage: [BASELINE=<commit>] services/web-ui/prepare-context.sh [OUT_DIR]   (default OUT: build-context/web-ui)
# BASELINE is the git commit whose src/streamscope/static is shipped. It defaults to af75523 (monolith 0.18.0); run this on a commit
# that contains the UI you want to release (1.1.0 needs the theme/icon commit, 1.2.0 the email form commit d4a0425; the old 1eab3b9 baseline has none of it).
# The resolved short sha is written into the build copy of the Dockerfile (ARG BASELINE) and the image label.
set -euo pipefail
BASELINE="${BASELINE:-af75523}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OUT="${1:-$ROOT/build-context/web-ui}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
BASELINE="$(git -C "$ROOT" rev-parse --short=7 "${BASELINE}^{commit}")"
rm -rf "$OUT"; mkdir -p "$OUT/static"
git -C "$ROOT" archive "$BASELINE" src/streamscope/static | tar -x --strip-components=3 -C "$OUT/static"
sed "s/^ARG BASELINE=.*/ARG BASELINE=$BASELINE/" "$ROOT/services/web-ui/Dockerfile" > "$OUT/Dockerfile"
cp "$ROOT/services/web-ui/nginx.conf" "$OUT/"
if command -v sha256sum >/dev/null; then SUM=(sha256sum); else SUM=(shasum -a 256); fi
( cd "$OUT/static" && "${SUM[@]}" ./* | sed 's# \./# #' ) > "$OUT/static.sha256"
echo "$BASELINE" > "$OUT/BASELINE"
cat "$OUT/static.sha256"
echo "context ready: $OUT (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"))"
