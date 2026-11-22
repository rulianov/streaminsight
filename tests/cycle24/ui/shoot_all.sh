#!/bin/sh
# Cycle 24 UI shots (light and dark) of Admin > Maintenance "Media cache", its preview and results dialogs, the Health
# disk band with the Manage link, the Inspector "Keep in cache" toggle and a phone-width card, against
# tests/cycle24/ui/run_local.py on :18242 filled by tests/cycle24/ui/prepare_state.py.
# Usage: tests/cycle24/ui/shoot_all.sh <chrome-or-edge-binary> <media dir>
set -eu
chrome=${1:?chrome binary}
media=${2:?media dir}
here=$(cd "$(dirname "$0")" && pwd)
shoot="$here/../../cycle20/ui/shoot.mjs"
out="$here/shots"
base=http://127.0.0.1:18242
mkdir -p "$out"
wait='await new Promise((r) => setTimeout(r, 2500))'
for theme in light dark; do
  node "$shoot" "$chrome" "$out/media-cache-card-$theme.png" $theme 1440 1500 "$base/#admin/maintenance" '#media-cache' "$wait"
  node "$shoot" "$chrome" "$out/media-cache-preview-$theme.png" $theme 1440 1000 "$base/#admin/maintenance" '-' "$wait; MC.openPlan(MC.ORDER); $wait"
  node "$shoot" "$chrome" "$out/media-cache-preview-proxy-$theme.png" $theme 1440 1000 "$base/#admin/maintenance" '-' "$wait; MC.openPlan(['proxy']); $wait"
  node "$shoot" "$chrome" "$out/media-cache-results-$theme.png" $theme 1440 900 "$base/#admin/maintenance" '-' "$wait; await MC.openResults(); $wait"
  node "$shoot" "$chrome" "$out/media-cache-settings-$theme.png" $theme 1440 1000 "$base/#admin/maintenance" '#mc-settings' "$wait"
  node "$shoot" "$chrome" "$out/health-disk-cache-$theme.png" $theme 1440 1000 "$base/#health" '#health-storage' "$wait"
  node "$shoot" "$chrome" "$out/inspector-keep-in-cache-$theme.png" $theme 1440 900 "$base/#inspector" '#cache-pin-btn' "$wait; await Insp.open('a', '$media/fill-0.ts'); $wait"
  node "$shoot" "$chrome" "$out/media-cache-card-375-$theme.png" $theme 375 1400 "$base/#admin/maintenance" '#media-cache' "$wait"
done
