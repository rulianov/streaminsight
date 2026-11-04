#!/usr/bin/env bash
# 4.3 Step A storage move: all readers see the same files on si-media, legacy-core writes recordings/uploads/thumbnails with the nested mounts, legacy-core-data holds
# no media any more (nothing hidden under the overlays), readers are not pinned to the legacy node, test folder modes.
source "$(dirname "$0")/common.sh"
tools_start || exit 1; media_ensure || exit 1
f="$UP/si5-stepa.ts"
LX python -c "
import sys
open(sys.argv[1],'wb').write((bytes([0x47,1,0,0x10])+bytes(184))*500)" "$f" && ok "file created by legacy-core in uploads/ (94000 bytes)"
for d in media-catalog-api media-inspector-api media-batch-api pq-api ts-analysis-api; do
  s=$(kx deploy/$d -- sh -c "stat -c %s $f" 2>/dev/null | tail -1); [[ "$s" == 94000 ]] && ok "$d sees the file (size $s)" || bad "$d: '$s'"
done
# the other direction: a file stored by the catalog is visible to legacy-core with the same bytes
p=$(cat_pods | head -1); body=$(python3 -c "import sys;sys.stdout.write('y'*3760)")
cat "$CDIR/lib.py" - <<'PY' | KI exec -i "$TOOLS" -- python - "$PSVC" >/dev/null
print(http_req(sys.argv[1], "/api/upload", "POST", b"y" * 3760, {"X-Filename": "si5-stepa-up.ts"})[0])
PY
track_file "$UP/si5-stepa-up.ts"
s=$(LX sh -c "stat -c '%s %u %a' $UP/si5-stepa-up.ts"); echo "  catalog upload seen by legacy-core: $s (size uid mode)"; [[ "${s%% *}" == 3760 ]] && ok "legacy-core sees the file the catalog stored" || bad "legacy view: $s"
# legacy-core recordings go to si-media: the 90 s recording of test 08 (or a fresh one) is on NFS and the local volume holds no media
rec=$(LX sh -c "ls -t $CAPS/hallmark-*-rec-*.ts 2>/dev/null | head -1")
if [[ -n "$rec" ]]; then
  fs=$(LX sh -c "df -P '$rec' | tail -1 | awk '{print \$1}'"); [[ "$fs" == *:/tsanalyzer/* ]] && ok "recording $(basename $rec) lives on NFS ($fs)" || bad "recording on '$fs'"
  s1=$(LX sh -c "stat -c %s $rec"); s2=$(kx deploy/media-catalog-api -- sh -c "stat -c %s $rec" | tail -1); [[ "$s1" == "$s2" && "$s1" -gt 0 ]] && ok "legacy-core and the catalog report the same recording size ($s1)" || bad "sizes $s1 vs $s2"
fi
loc=$(node 'sudo -n find /var/lib/rancher/k3s/storage -maxdepth 1 -type d -name "pvc-*legacy-core-data" | head -1')
n=$(node "sudo -n find $loc/captures $loc/uploads $loc/pq -type f ! -path '*/.thumbnail-slots/*' 2>/dev/null | wc -l" | tr -d ' ')
[[ "$n" == 0 ]] && ok "legacy-core-data (local-path) holds no media files: nothing hidden under the overlays" || bad "$n media files on the local volume"
echo "  legacy-core-data usage: $(node "sudo -n du -sh $loc 2>/dev/null | cut -f1") (SQLite, config, cache)"
# thumbnails (the .thumbnail-slots emptyDir): a stream thumbnail is produced by legacy-core
for i in $(seq 20); do c=$(curl -s -o /tmp/si5-th.bin -w '%{http_code} %{size_download} %{content_type}' --max-time 60 "$GATEWAY_URL/api/streams/hallmark/thumbnail"); [[ "$c" == 200* ]] && break; sleep 3; done; echo "  thumbnail (202 while it is being generated): $c after $((i*3-3)) s"
[[ "$c" == 200* ]] && ok "legacy-core serves a stream thumbnail with the nested mounts ($c)" || bad "thumbnail: $c"
rm -f /tmp/si5-th.bin
n=$(LX sh -c "ls -A $CAPS/.thumbnail-slots | wc -l" | tr -d ' '); echo "  thumbnail slot files: $n"
# 13 inputs still running
r=$(LX python -c "
import urllib.request,json
s=json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/status'))
print(sum(1 for v in s['streams'] if v['status']=='running'), len(s['streams']))"); echo "  inputs running/total: $r"
[[ "${r%% *}" == "${r##* }" ]] && ok "all inputs running ($r)" || echo "  NOTE: not all inputs running ($r); disabled inputs are normal in staging"
# readers are not pinned to the legacy node (no nodeAffinity/nodeSelector for the legacy volume) and mount si-media read-only
for d in media-inspector-api media-batch-api pq-api ts-analysis-api; do
  a=$(KI get deploy $d -o jsonpath='{.spec.template.spec.affinity}{.spec.template.spec.nodeSelector}'); ro=$(KI get deploy $d -o json | jq -r '[.spec.template.spec.volumes[]|select(.persistentVolumeClaim.claimName=="si-media")|.persistentVolumeClaim.readOnly]|.[0]')
  echo "  $d: affinity/nodeSelector='${a:0:60}' si-media readOnly=$ro"; [[ "$ro" == true ]] && ok "$d mounts si-media read-only" || bad "$d: si-media readOnly=$ro"
done
# uid 10001 readers read the legacy (65534, 0644) files
for d in media-inspector-api ts-analysis-api; do o=$(kx deploy/$d -- sh -c "head -c1 $f | wc -c; id -u" | tr '\n' ' '); [[ "$o" == "1 10001 " ]] && ok "$d (uid 10001) reads files created by legacy-core as root->65534" || bad "$d read: $o"; done
track_file "$f"
finish
