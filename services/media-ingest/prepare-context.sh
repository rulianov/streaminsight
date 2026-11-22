#!/usr/bin/env bash
# Assemble the Kaniko build contexts of media-ingest and its two upload-server images. The streamscope package comes from
# the git baseline commit (never from the working tree; ./src is only read via `git archive`).
# BASELINE must be the cycle 20 merge commit (it has streamscope/ingest.py, upload_servers.py, ftpserver.py, inbox.py).
#
#   BASELINE=<sha> services/media-ingest/prepare-context.sh [OUT_DIR]     (default: build-context/media-ingest)
#   deploy/kaniko/build.sh media-ingest      build-context/media-ingest      "$(cat services/media-ingest/VERSION)-$(git rev-parse --short=7 HEAD)"
#   deploy/kaniko/build.sh media-ingest-sftp build-context/media-ingest-sftp 1.0.0-<sha7>
#   deploy/kaniko/build.sh media-ingest-smb  build-context/media-ingest-smb  1.0.0-<sha7>
set -euo pipefail
BASELINE="${BASELINE:?set BASELINE to the cycle 20 merge commit}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SVC="$ROOT/services/media-ingest"
OUT="${1:-$ROOT/build-context/media-ingest}"
git -C "$ROOT" cat-file -e "${BASELINE}^{commit}" || { echo "baseline $BASELINE not found" >&2; exit 1; }
git -C "$ROOT" cat-file -e "${BASELINE}:src/streamscope/ingest.py" || { echo "baseline $BASELINE has no streamscope/ingest.py" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT/baseline"
git -C "$ROOT" archive "$BASELINE" pyproject.toml src | tar -x -C "$OUT/baseline"
cp "$SVC/Dockerfile" "$SVC/pyproject.toml" "$SVC/VERSION" "$SVC/constraints.txt" "$OUT/"
cp -R "$SVC/src" "$SVC/tests" "$OUT/"
find "$OUT" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "$BASELINE" > "$OUT/BASELINE_COMMIT"
for image in sftp smb; do
  rm -rf "$OUT-$image"; mkdir -p "$OUT-$image"
  cp "$SVC/images/$image/"* "$OUT-$image/"
done
echo "contexts ready: $OUT, $OUT-sftp, $OUT-smb (baseline $(git -C "$ROOT" rev-parse --short "$BASELINE"), media-ingest $(cat "$SVC/VERSION"))"
