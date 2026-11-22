#!/bin/sh
# An encode of tests/cycle20/ui/make_media.sh's master with one dropped picture (n=100) and a damaged second
# (9-10.5 s noise + blur, low alignment confidence). Usage: tests/cycle21/ui/make_glitch.sh OUTDIR (after make_media.sh)
set -eu
out=${1:?output directory}
cd "$out"
ffmpeg -hide_banner -loglevel error -y -i ladder-master.mov \
  -vf "select='not(eq(n\,100))',setpts=N/25/TB,scale=1280:720,format=yuv420p,noise=alls=90:allf=t:enable='between(t\,9\,10.5)',boxblur=10:enable='between(t\,9\,10.5)'" \
  -r 25 -c:v libx264 -preset fast -b:v 1500k enc-720p-glitch.mp4
ls -l enc-720p-glitch.mp4
