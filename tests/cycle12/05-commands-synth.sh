#!/usr/bin/env bash
# Gate C on the synthetic engine=probe source (through probe-gateway Service G; the public route stays OFF): basic verbs, capture/record/in-use, trigger with the generator
# scaled to 0 for 8 s, error texts while the input is down. Files created are named c12-synth-srt-* and are deleted again through media-catalog.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
S=c12-synth-srt
bg_start cbasic "d_cmds.py basic $S"; bg_wait cbasic 240 || bad "basic phase timed out"; out=$(bg_out cbasic)
printf '%s\n' "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
drv_checks d_cmds.py arm $S
KI scale deploy/c12-gen-srt --replicas=0 >/dev/null; sleep 8; KI scale deploy/c12-gen-srt --replicas=1 >/dev/null
# the generator needs a moment; the trigger fires on the alarm, then records post_s=10 s
sleep 45
drv_checks d_cmds.py after $S
# input down: error texts of the monolith
KI scale deploy/c12-gen-srt --replicas=0 >/dev/null
for i in $(seq 1 30); do st=$(drv d_kvdump.py "$(synth_cr)" 2>/dev/null | grep '^status ='); [[ "$st" != *running* ]] && break; sleep 2; done; echo "  status while generator is down: $st"
drv_checks d_cmds.py notrunning $S
KI scale deploy/c12-gen-srt --replicas=1 >/dev/null
for i in $(seq 1 60); do st=$(drv d_kvdump.py "$(synth_cr)" 2>/dev/null | grep '^status ='); [[ "$st" == *running* ]] && break; sleep 3; done; echo "  after generator back: $st"
[[ "$st" == *running* ]] && ok "synthetic input recovered after the generator came back" || bad "synthetic input did not recover"
finish
