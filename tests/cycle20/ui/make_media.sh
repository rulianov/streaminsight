#!/bin/sh
# Synthetic master + 3 encodes for the cycle 20 W2 UI checks (16 s, testsrc2). Usage: tests/cycle20/ui/make_media.sh OUTDIR
set -eu
out=${1:?output directory}
mkdir -p "$out"
cd "$out"
ff() { ffmpeg -hide_banner -loglevel error -y "$@"; }
ff -f lavfi -i "testsrc2=size=1280x720:rate=25,format=yuv422p10le" -t 16 -c:v prores_ks -profile:v 3 ladder-master.mov
ff -i ladder-master.mov -vf scale=1280:720,format=yuv420p -c:v libx264 -preset fast -b:v 2500k -maxrate 2500k -bufsize 5000k enc-720p-2500k.mp4
ff -i ladder-master.mov -vf scale=960:540,format=yuv420p -c:v libx264 -preset fast -b:v 1000k -maxrate 1000k -bufsize 2000k enc-540p-1000k.mp4
ff -i ladder-master.mov -vf scale=640:360,format=yuv420p -c:v libx264 -preset fast -b:v 300k -maxrate 300k -bufsize 600k -f mpegts enc-360p-300k.ts
ls -l
