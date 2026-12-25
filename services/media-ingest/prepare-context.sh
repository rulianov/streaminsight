#!/usr/bin/env bash
# Assemble the build contexts of media-ingest and its two upload-server images: the shared code (pyproject.toml, src) into
# baseline/, and services/media-ingest.
# Usage: services/media-ingest/prepare-context.sh [OUT_DIR]   (default: build-context/media-ingest; also writes OUT_DIR-sftp, OUT_DIR-smb)
# Then:  deploy/kaniko/build.sh media-ingest      build-context/media-ingest      <tag>      (or: ./si build media-ingest)
#        deploy/kaniko/build.sh media-ingest-sftp build-context/media-ingest-sftp <tag>
#        deploy/kaniko/build.sh media-ingest-smb  build-context/media-ingest-smb  <tag>
set -euo pipefail
source "$(dirname "$0")/../context-lib.sh"
OUT="${1:-$ROOT/build-context/media-ingest}"
rm -rf "$OUT"; mkdir -p "$OUT"
si_shared "$OUT"
si_service "$OUT" media-ingest Dockerfile pyproject.toml constraints.txt src tests
si_stamp "$OUT"
for image in sftp smb; do
  rm -rf "$OUT-$image"; mkdir -p "$OUT-$image"
  cp "$ROOT/services/media-ingest/images/$image/"* "$OUT-$image/"
  si_stamp "$OUT-$image"
done
echo "contexts ready: $OUT, $OUT-sftp, $OUT-smb (media-ingest $VERSION, commit $COMMIT)"
