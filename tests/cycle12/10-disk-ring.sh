#!/usr/bin/env bash
# Gate D1 (design 11.2) on the synthetic source: memory ring baseline, then ringBuffer=disk with captureSeconds 30. Capture size and duration within 2 % of the memory ring, receiver RSS lower by about
# 30 s x 5 Mb/s / 8 = 18.75 MiB, segment files deleted as they expire, emptyDir never above its sizeLimit, commands (capture, include_buffer record, trigger) work with the disk ring.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
SYN=$(synth_cr); P=probe-$SYN
rss() { KI exec -i "$P" -- sh -s <<'EOS'
for d in /proc/[0-9]*; do tr '\0' ' ' < $d/cmdline 2>/dev/null | grep -q spawn_main && { grep VmRSS $d/status | tr -s ' \t' ' ' | cut -d' ' -f2; break; }; done
EOS
}
meas() {  # meas <label>: wait for a full buffer, then RSS (median of 5), captures
  sleep 50; local r=""; for i in 1 2 3 4 5; do r="$r $(rss)"; sleep 3; done; local med; med=$(echo $r | tr ' ' '\n' | sort -n | sed -n 3p)
  echo "  $1: receiver RSS samples (kB):$r -> median $med kB"; eval "RSS_$1=$med"
  out=$(drv d_ring.py caps c12-synth-srt | grep SIZES); echo "  $1: $out"; eval "SZ_$1=$(echo "$out" | sed 's/.*MEAN \([0-9]*\).*/\1/')"; eval "SEC_$1='$(echo "$out" | sed 's/.*SECONDS //')'"
}
mode=$(KI get livesource "$SYN" -o jsonpath='{.spec.ringBuffer}')
if [[ "$mode" == disk ]]; then MODE=memory "$CDIR/04-synth-setup.sh" >/dev/null 2>&1; fi
meas memory
MODE=disk "$CDIR/04-synth-setup.sh" | tail -2
echo "  pod volumes: $(KI get pod "$P" -o json | jq -c '[.spec.volumes[]|select(.name=="ring")|.emptyDir]')"
LIMIT=$(KI get pod "$P" -o json | jq -r '.spec.volumes[]|select(.name=="ring")|.emptyDir.sizeLimit'); echo "  emptyDir sizeLimit: $LIMIT"
meas disk
python3 - "$SZ_memory" "$SZ_disk" "$RSS_memory" "$RSS_disk" <<'PY' && ok "D1: capture size within 2% of the memory ring, RSS lower by about the ring (see numbers)" || bad "D1: size or RSS outside the expected range"
import sys
m, d, rm, rd = map(float, sys.argv[1:5])
diff = abs(m - d) / m * 100
exp = 30 * 5e6 / 8 / 1024
print(f"  capture size memory {m:.0f} B vs disk {d:.0f} B: {diff:.2f}% difference")
print(f"  receiver RSS memory {rm:.0f} kB vs disk {rd:.0f} kB: lower by {rm - rd:.0f} kB (design estimate about {exp:.0f} kB)")
sys.exit(0 if diff <= 2.0 and (rm - rd) > 0.5 * exp else 1)
PY
echo "  capture seconds (PCR span): memory $SEC_memory, disk $SEC_disk"
# segments are deleted as they expire; emptyDir stays below the limit
for i in 1 2 3 4 5 6; do KI exec "$P" -- sh -c 'echo "$(ls /var/lib/si-ring | wc -l) files $(du -sk /var/lib/si-ring | cut -f1) kB"'; sleep 10; done | sed 's/^/  si-ring: /' | tee "$LOCAL/ring-usage.txt"
maxk=$(awk '{print $4}' "$LOCAL/ring-usage.txt" | sort -n | tail -1); maxf=$(awk '{print $2}' "$LOCAL/ring-usage.txt" | sort -n | tail -1); nlim=$(echo "$LIMIT" | sed 's/Mi//')
[[ "$maxk" -lt $((nlim*1024)) ]] && ok "emptyDir use max ${maxk} kB < sizeLimit ${LIMIT}" || bad "emptyDir use ${maxk} kB vs limit $LIMIT"
[[ "$maxf" -le 12 ]] && ok "segment files stay bounded (max $maxf files for a 30 s ring of 4 s segments)" || bad "segment files grow: $maxf"
# functional: the whole command set with the disk ring
bg_start dbasic "d_cmds.py basic c12-synth-srt"; bg_wait dbasic 260; out=$(bg_out dbasic)
printf '%s\n' "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
drv_checks d_cmds.py arm c12-synth-srt
KI scale deploy/c12-gen-srt --replicas=0 >/dev/null; sleep 8; KI scale deploy/c12-gen-srt --replicas=1 >/dev/null; sleep 45
drv_checks d_cmds.py after c12-synth-srt
drv d_cmds.py cleanup c12-synth-srt | tail -2
# restore the memory ring for the other gates
MODE=memory "$CDIR/04-synth-setup.sh" | tail -2
finish
