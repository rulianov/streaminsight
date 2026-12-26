#!/usr/bin/env bash
# All measurements, one at a time, inside the pod. Usage: run_all.sh SAMPLEDIR RESULTFILE [cpu|detect]
set -eu
cd "$(dirname "$0")"
S=${1:?sample directory}; R=${2:?result file}; what=${3:-cpu}
if [ "$what" = cpu ]; then
  for f in h264-720p60-8M h264-1080i30-8M h264-1080i30-8M-opengop h264-1080p60-12M hevc-1080p30-5M hevc-1080p60-8M \
           mpeg2-720p60-15M mpeg2-1080i30-15M hevc-2160p60-20M; do
    for mode in key all; do python3 measure.py "$S/$f.ts" --frames "$mode" --loops 3 >> "$R"; done
  done
  python3 measure.py "$S/h264-1080i30-8M.ts" --streams audio --loops 3 >> "$R"
  python3 measure.py "$S/h264-1080i30-8M.ts" --streams video --loops 3 >> "$R"
else
  for f in "$S"/detect-*.ts; do python3 measure.py "$f" --trace >> "$R"; done
  python3 measure.py "$S/detect-h264-1080i30-gop1s.ts" --frames all --trace >> "$R"
fi
echo DONE >> "$R.$what.done"
