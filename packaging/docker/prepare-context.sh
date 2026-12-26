#!/usr/bin/env bash
# Assemble the build context of the Docker (single container) image.
# Usage: [COMMIT=<commit>] packaging/docker/prepare-context.sh [OUT_DIR]     (default OUT: build-context/streamscope)
# Without COMMIT the files are taken from the WORKING TREE, like the service images (services/context-lib.sh); with COMMIT=<commit>
# they are taken from that commit.
# Writes OUT/{pyproject.toml,src,tests,packaging/upload-servers,share-page,constraints.txt,si-healthcheck,selftest.py,Dockerfile},
# OUT/VERSION = <product version>-<commit7> (a unique tag for registries with immutable tags) and OUT/COMMIT.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
COMMIT_ARG="${COMMIT:-}"
source "$HERE/../../services/context-lib.sh"
OUT="${1:-$ROOT/build-context/streamscope}"
rm -rf "$OUT"; mkdir -p "$OUT"
if [[ -n "$COMMIT_ARG" ]]; then
  git -C "$ROOT" cat-file -e "${COMMIT_ARG}^{commit}" || { echo "commit $COMMIT_ARG not found" >&2; exit 1; }
  COMMIT="$(git -C "$ROOT" rev-parse --short=12 "${COMMIT_ARG}^{commit}")"
  VERSION="$(git -C "$ROOT" show "${COMMIT}:VERSION" | tr -d '[:space:]')"
  git -C "$ROOT" archive "$COMMIT" pyproject.toml src tests packaging/upload-servers | tar -x -C "$OUT"
  mkdir -p "$OUT/share-page"               # a commit from before 2.5.0 has no read-only page
  if git -C "$ROOT" cat-file -e "$COMMIT:services/web-ui/share" 2>/dev/null; then
    git -C "$ROOT" archive "$COMMIT:services/web-ui/share" | tar -x -C "$OUT/share-page"
  fi
else
  si_copy "$OUT" pyproject.toml src tests packaging/upload-servers
  si_copy "$OUT/.tree" services/web-ui/share
  mv "$OUT/.tree/services/web-ui/share" "$OUT/share-page"; rm -rf "$OUT/.tree"
fi
cp "$HERE/constraints.txt" "$HERE/si-healthcheck" "$HERE/selftest.py" "$HERE/Dockerfile" "$OUT/"
SHORT="${COMMIT:0:7}"; [[ "$COMMIT" == *-dirty ]] && SHORT="$SHORT-dirty"
echo "${VERSION}-${SHORT}" > "$OUT/VERSION"
echo "$COMMIT" > "$OUT/COMMIT"
echo "context ready: $OUT (version $VERSION, commit $COMMIT)"
