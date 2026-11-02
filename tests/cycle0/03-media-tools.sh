#!/usr/bin/env bash
# ffmpeg 9.0.2+ with libvmaf, and all D7 tools inside the image (si-media-base / legacy-core).
source "$(dirname "$0")/common.sh"
: "${LEGACY_IMAGE:?set LEGACY_IMAGE (or SI_MEDIA_BASE_IMAGE) to a built image ref}"
IMG="${SI_MEDIA_BASE_IMAGE:-$LEGACY_IMAGE}"
OVR='{"spec":{"containers":[{"name":"si-tools","image":"'"$IMG"'","command":["bash","-c"],"args":["set -e; ffmpeg -hide_banner -version | head -1; ffmpeg -hide_banner -filters | grep libvmaf; ffmpeg -hide_banner -protocols | grep -E \"srt|rist\"; for t in ffprobe srt-live-transmit ristreceiver ccextractor tesseract; do command -v $t; done; tesseract --list-langs | grep eng; python --version"]}]}}'
out=$(K -n "$STG_NS" run si-tools --image="$IMG" --restart=Never --rm -i --quiet --overrides="$OVR" 2>&1) ; rc=$?
echo "$out"
[[ $rc -eq 0 ]] && ok "tools present" || bad "tool check failed"
echo "$out" | grep -Eq 'ffmpeg version (n)?(9\.[0-9]+\.[0-9]+|[1-9][0-9]+\.)' && ok "ffmpeg >= 9.0.2" || bad "ffmpeg version not >= 9.0.2"
echo "$out" | grep -q 'Python 3.12' && ok "python 3.12" || bad "python is not 3.12"
finish
