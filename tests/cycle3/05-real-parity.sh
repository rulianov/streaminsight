#!/usr/bin/env bash
# 6.4 with real content: live buffer captures of the staging inputs (see common.sh real_ensure).
#  align: two overlapping ~60 s buffers of one input (~20 Mbps H.264); captions: a buffer with MPEG-2 video and DVB teletext
#  subtitles; audio: the first sports1 buffer. Same equality rules as 04. Jobs are long (minutes); also feeds the RSS notes in 08.
source "$(dirname "$0")/common.sh"
JOB_TIMEOUT="${REAL_JOB_TIMEOUT:-1200}"
need_pf; real_ensure || { bad "no real captures (is the staging input receiving?)"; finish; exit 1; }
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
source "$(dirname "$0")/parity-lib.sh"
align_case "real align" "{\"a\":\"$RA\",\"b\":\"$RB\"}"
caption_case "real captions (teletext)" "$RC"
audio_case "real audio" "$RA"
finish
