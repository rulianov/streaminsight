#!/usr/bin/env bash
# Synthetic transport streams for the content-check measurement. Needs FFmpeg with libx264 and libx265.
# Usage: make_samples.sh OUTDIR
set -euo pipefail
OUT=${1:?output directory}; mkdir -p "$OUT"
FF=(ffmpeg -nostdin -y -hide_banner -loglevel error)
AUD=(-c:a ac3 -ar 48000 -b:a:0 384k -ac:a:0 6 -b:a:1 192k -ac:a:1 2)
TONE='anoisesrc=r=48000:c=pink:a=0.2'
INTERLACE='tinterlace=interleave_top,fieldorder=tff'

x264() { echo "-c:v libx264 -preset fast -pix_fmt yuv420p -b:v $1 -minrate $1 -maxrate $1 -bufsize $1 -g $2 -keyint_min $2 -sc_threshold 0"; }
x265() { echo "-c:v libx265 -preset veryfast -b:v $1 -maxrate $1 -bufsize $1"; }
m2v()  { echo "-c:v mpeg2video -pix_fmt yuv420p -b:v $1 -minrate $1 -maxrate $1 -bufsize 8M -g $2 -bf 2 -sc_threshold 1000000000"; }

# cpu NAME SIZE SOURCE_RATE POSTFILTER ENCODER_ARGS...  (20 s of moving picture with temporal noise)
cpu() {
  local name=$1 size=$2 rate=$3 post=$4; shift 4
  [ -s "$OUT/$name.ts" ] && return
  "${FF[@]}" -f lavfi -i "testsrc2=s=$size:r=$rate,noise=alls=8:allf=t${post:+,$post}" -f lavfi -i "$TONE" -f lavfi -i "$TONE" \
    -map 0:v -map 1:a -map 2:a -t 20 "$@" "${AUD[@]}" -f mpegts "$OUT/$name.ts"
  echo "$name"
}
cpu h264-720p60-8M    1280x720  60000/1001 ""           $(x264 8M 60)
cpu h264-1080i30-8M   1920x1080 60000/1001 "$INTERLACE" $(x264 8M 30) -flags +ildct+ilme -x264opts tff=1
cpu h264-1080i30-8M-opengop 1920x1080 60000/1001 "$INTERLACE" $(x264 8M 30) -flags +ildct+ilme -x264opts tff=1:open-gop=1
cpu h264-1080p60-12M  1920x1080 60000/1001 ""           $(x264 12M 60)
cpu hevc-1080p30-5M   1920x1080 30000/1001 ""           $(x265 5M) -pix_fmt yuv420p -x265-params keyint=60:min-keyint=60:scenecut=0:log-level=error
cpu hevc-1080p60-8M   1920x1080 60000/1001 ""           $(x265 8M) -pix_fmt yuv420p -x265-params keyint=120:min-keyint=120:scenecut=0:log-level=error
cpu mpeg2-720p60-15M  1280x720  60000/1001 ""           $(m2v 15M 30)
cpu mpeg2-1080i30-15M 1920x1080 60000/1001 "$INTERLACE" $(m2v 15M 15) -flags +ildct+ilme
cpu hevc-2160p60-20M  3840x2160 60000/1001 ""           $(x265 20M) -pix_fmt yuv420p10le -x265-params keyint=120:min-keyint=120:scenecut=0:log-level=error

# detect NAME SIZE RATE POSTFILTER ENCODER_ARGS...
# 0-21.3 normal, 21.3-46.3 black, 46.3-67.6 normal, 67.6-92.6 frozen, 92.6-113.9 normal, 113.9-138.9 silent, 138.9-154 normal
detect() {
  local name=$1 size=$2 rate=$3 post=$4; shift 4
  [ -s "$OUT/$name.ts" ] && return
  local src="testsrc2=s=$size:r=$rate,noise=alls=8:allf=t"
  "${FF[@]}" \
    -f lavfi -t 21.3 -i "$src" -f lavfi -t 25 -i "color=black:s=$size:r=$rate,noise=alls=2:allf=t" \
    -f lavfi -t 21.3 -i "$src" -f lavfi -t 1 -i "$src" -f lavfi -t 62.6 -i "$src" \
    -f lavfi -t 154 -i "$TONE" \
    -filter_complex "[3:v]trim=end_frame=1,loop=loop=-1:size=1,setpts=N/FRAME_RATE/TB,trim=duration=25[frz];
      [0:v][1:v][2:v][frz][4:v]concat=n=5:v=1:a=0${post:+,$post}[v];
      [5:a]volume=volume=0:enable='between(t,113.9,138.9)',asplit=2[a1][a2]" \
    -map '[v]' -map '[a1]' -map '[a2]' "$@" "${AUD[@]}" -t 154 -f mpegts "$OUT/$name.ts"
  echo "$name"
}
detect detect-h264-1080i30-gop1s 1920x1080 60000/1001 "$INTERLACE" $(x264 8M 30) -flags +ildct+ilme -x264opts tff=1
# Small pictures for the other codecs and GOP lengths: the detector scales to 320 px, and these encode much faster.
detect detect-h264-360p30-gop4s   640x360 30000/1001 "" $(x264 1500k 120)
detect detect-hevc-360p30-gop2s   640x360 30000/1001 "" $(x265 1M) -pix_fmt yuv420p -x265-params keyint=60:min-keyint=60:scenecut=0:log-level=error
detect detect-mpeg2-360p60-gop05s 640x360 60000/1001 "" $(m2v 4M 30)

# Still picture with a small moving box, 40 s: how small a movement still counts as "not frozen".
# The 32 px box covers about 0.4 % of the picture, the 96 px box 4 %.
for box in 32 96; do
  [ -s "$OUT/still-box$box.ts" ] && continue
  "${FF[@]}" -f lavfi -i "color=c=gray:s=640x360:r=30,noise=alls=12:allf=u" -f lavfi -i "color=c=white:s=${box}x${box}:r=30" \
    -filter_complex "[0:v]trim=end_frame=1,loop=loop=-1:size=1,setpts=N/30/TB[bg];
      [bg][1:v]overlay=x='100+mod(n\,37)*8':y='80+mod(n\,23)*5',trim=duration=40" \
    -c:v libx264 -preset veryfast -b:v 2M -g 30 -pix_fmt yuv420p -f mpegts "$OUT/still-box$box.ts"
  echo "still-box$box"
done
