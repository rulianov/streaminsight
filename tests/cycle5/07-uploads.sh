#!/usr/bin/env bash
# 6.6 Legacy POST /api/upload through the gateway: 2 GiB single request (201, analysis_id, source, sha256 of the download, P RSS flat), Expect: 100-continue,
# header-only oversize / zero length; tus protocol details and a small real TS through tus with analyze=true.
source "$(dirname "$0")/common.sh"
tools_start || exit 1
SAMP=$(mktemp); SAMPLER_PID=$(cat_sampler "$SAMP" 2); trap 'kill $SAMPLER_PID 2>/dev/null; rm -f $SAMP' EXIT
free0=$(root_free_mb)
absorb < <(T expect100.py "$(echo $GSVC | sed 's#http://##')")
out=$(T upload_single.py "$GSVC" 2147483648 si5-2g.ts si5-seed-2g 2>&1); echo "$out" | grep -v '^PATH' | absorb
echo "$out" | grep '^PATH' | sed 's/^PATH //' | while read -r p aid x; do track_file "$p"; echo "AID $aid" ; done | tee /tmp/si5-aid.txt >/dev/null
kill $SAMPLER_PID 2>/dev/null; cat_peaks "$SAMP" | sed 's/^/  /'
read -r _ peak dirty cpu < <(cat_peaks "$SAMP" | awk '/^ALL/')
[[ -n "$peak" ]] && awk -v p="$peak" 'BEGIN{exit !(p<300)}' && ok "catalog pod RSS (anon) peak ${peak} MiB (< 300 MiB) during the 2 GiB upload; dirty page cache peak ${dirty} MiB" || bad "RSS peak '${peak}' MiB"
m=$(Tb lib_probe.py "$PSVC" "$UP/si5-2g.ts"); echo "  title in the P list: $m"; [[ "$m" == "Big upload" ]] && ok "P lists the 2 GiB upload with its title (meta.source checked in 03)" || bad "title '$m'"
free1=$(root_free_mb); d=$((free0-free1)); (( d < 200 )) && ok "node root disk delta ${d} MB during the 2 GiB upload" || bad "root disk delta ${d} MB"
# small real TS through tus
LXI python - "$CAPS/si5-src.ts" 20 < "$ROOT/tests/cycle6/make_scte_ts.py" >/dev/null 2>&1 && ok "source TS (30 s H.264 + AC-3) created" || bad "make_scte_ts failed"
track_file "$CAPS/si5-src.ts"
while IFS= read -r line; do case "$line" in PATH\ *) set -- ${line#PATH }; track_file "$1"; echo "$3" >> /tmp/si5-aid2.txt;; PASS:*) ok "${line#PASS: }";; FAIL:*) bad "${line#FAIL: }";; *) echo "  $line";; esac; done < <(T tus_small.py "$PSVC" "$GSVC" "$CAPS/si5-src.ts" si5-tus-small.ts)
finish
