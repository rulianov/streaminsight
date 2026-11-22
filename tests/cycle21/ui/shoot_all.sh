#!/bin/sh
# Cycle 21 W4 shots (light and dark) against tests/cycle21/ui/run_local.py on :18210 with the "Ladder W4" set
# (make_media.sh + make_glitch.sh), the "Alignment cases" set (tests/cycle21/gen_media.py ref/crop/dropdup/interlaced)
# and at least one report. Usage: tests/cycle21/ui/shoot_all.sh <chrome-or-edge-binary>
set -eu
chrome=${1:?chrome binary}
here=$(cd "$(dirname "$0")" && pwd)
shoot="$here/../../cycle20/ui/shoot.mjs"
out="$here/shots"
url=http://127.0.0.1:18210/#quality
mkdir -p "$out"
sel='const sel = async (batch, name, at, mode) => { const ids = PQ.jobs.filter((j) => j.status === "complete" && j.batch_name === batch).map((j) => j.id); await showPqResults(ids, {scroll: false}); const row = PQ.rows.find((r) => r.r.output.name.includes(name)); PqViewer.setMode(mode); await PqViewer.select(row.id, at(row)); await new Promise((r) => setTimeout(r, 1500)); };'
worst='(row) => PqViewer.computeWorst(row, "vmaf")[0]'
low='(row) => pqFrameAt(row.r, PqViewer.lowRuns(row)[0][0] + 0.2)'
for theme in light dark; do
  node "$shoot" "$chrome" "$out/pq-viewer-sbs-$theme.png" $theme 1440 1000 "$url" '#pq-result' "$sel await sel('Ladder W4', '540p', $worst, 'sbs')"
  node "$shoot" "$chrome" "$out/pq-viewer-split-$theme.png" $theme 1440 1000 "$url" '#pq-viewer' "$sel await sel('Ladder W4', '360p', $worst, 'split'); PqViewer.stage.split = 0.35; PqViewer.render()"
  node "$shoot" "$chrome" "$out/pq-viewer-diff-$theme.png" $theme 1440 1000 "$url" '#pq-viewer' "$sel await sel('Ladder W4', 'glitch', (row) => 60, 'diff')"
  node "$shoot" "$chrome" "$out/pq-worst-chips-$theme.png" $theme 1440 700 "$url" '.pqv-transport' "$sel await sel('Ladder W4', 'glitch', $worst, 'sbs'); window.scrollBy(0, 0)"
  node "$shoot" "$chrome" "$out/pq-low-confidence-band-$theme.png" $theme 1440 1000 "$url" '#pq-result' "$sel await sel('Alignment cases', 'crop', $low, 'split')"
  node "$shoot" "$chrome" "$out/pq-viewer-1920-$theme.png" $theme 1920 1200 "$url" '#pq-result' "$sel await sel('Ladder W4', '720p-2500k', $worst, 'sbs')"
  node "$shoot" "$chrome" "$out/pq-viewer-375-$theme.png" $theme 375 812 "$url" '#pq-viewer' "$sel await sel('Ladder W4', '540p', $worst, 'sbs')"
  node "$shoot" "$chrome" "$out/insp-from-pq-$theme.png" $theme 1440 1000 "$url" '-' "$sel await sel('Ladder W4', 'glitch', (row) => 120, 'sbs'); await PqViewer.openInInspector(); await new Promise((r) => setTimeout(r, 2500)); window.scrollTo(0, 0)"
  node "$shoot" "$chrome" "$out/pq-reports-band-$theme.png" $theme 1440 900 "$url" '#pq-reports' ''
done
