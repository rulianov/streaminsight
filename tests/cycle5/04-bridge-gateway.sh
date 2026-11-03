#!/usr/bin/env bash
# 6.3/6.8 Metadata bridge (write-through, importer, on-demand import, no write loop) and route ownership through the gateway (X-Served-By on the 7 matches,
# POST /api/capture, /stop, /trigger still legacy-core, other services keep their paths, a real buffer capture via the gateway).
source "$(dirname "$0")/common.sh"
tools_start; media_ensure || exit 1
while IFS= read -r line; do case "$line" in TRACK*) track_file "${line#TRACK }";; PASS:*) ok "${line#PASS: }";; FAIL:*) bad "${line#FAIL: }";; *) echo "  $line";; esac; done < <(T bridge.py "$LSVC" "$PSVC" "$GSVC" "$CAPS" "$RUN")
# gateway from the workstation too (the node address)
for p in /api/files /v1/files; do h=$(curl -s -m 20 -D - -o /dev/null "$GATEWAY_URL$p" | tr -d '\r' | grep -i '^x-served-by' | head -1); [[ "$h" == *media-catalog* ]] && ok "GATEWAY_URL $p -> media-catalog" || bad "GATEWAY_URL $p: '$h'"; done
finish
