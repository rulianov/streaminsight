#!/usr/bin/env bash
# 6.0 Preconditions after Step A: mounts, modes, pods, readiness, config, pip freeze equality.
source "$(dirname "$0")/common.sh"
tools_start; W=$(mktemp -d)
LX sh -c "test -e $CAPS/.si5-start || touch $CAPS/.si5-start"   # cleanup removes hallmark-*/si5-* captures newer than this marker
# pods
pods=$(cat_pods | tr '\n' ' '); [[ $(echo $pods | wc -w) -ge 2 ]] && ok "media-catalog-api pods running: $pods" || bad "fewer than 2 catalog pods"
bad_ones=$(live_pods_ready | awk '$1!="true"||$2!=0' | wc -l | tr -d ' '); [[ $bad_ones == 0 ]] && ok "all catalog pods ready, 0 restarts" || bad "$bad_ones pods not ready or restarted"
for d in legacy-core media-inspector-api media-batch-api pq-api ts-analysis-api; do
  r=$(KI get deploy $d -o jsonpath='{.status.readyReplicas}/{.spec.replicas}' 2>/dev/null); [[ "${r%/*}" == "${r#*/}" && -n "$r" ]] && ok "deploy/$d ready $r" || bad "deploy/$d $r"
done
# 1. legacy-core mounts
m=$(LX sh -c 'grep -E " /var/lib/streamscope/(captures|uploads|pq|captures/.thumbnail-slots) " /proc/mounts | cut -d" " -f1,2,3')
echo "$m" | sed 's/^/    /'
for p in captures uploads pq; do echo "$m" | grep -qE ":/tsanalyzer/pvc-.* /var/lib/streamscope/$p nfs4" && ok "legacy-core: NFS at $p" || bad "legacy-core: no NFS mount at $p"; done
echo "$m" | grep -q "/var/lib/streamscope/captures/.thumbnail-slots " && ok "legacy-core: .thumbnail-slots is its own mount (emptyDir)" || bad "no .thumbnail-slots emptyDir mount"
# 2. readers
for d in media-inspector-api media-batch-api pq-api ts-analysis-api; do
  claim=$(KI get deploy $d -o jsonpath='{.spec.template.spec.volumes[*].persistentVolumeClaim.claimName}')
  [[ " $claim " == *" si-media "* && " $claim " != *" legacy-core-data "* ]] && ok "$d mounts si-media (claims: $claim)" || bad "$d claims: $claim"
done
# 3. modes
p0=$(cat_pods | head -1)
modes=$(KI exec "$p0" -c media-catalog-api -- sh -c 'for d in captures uploads pq pq/references pq/outputs .staging; do echo "$d $(stat -c %a /var/lib/streamscope/$d)"; done' 2>/dev/null)
echo "$modes" | tr '\n' ';'; echo
[[ $(echo "$modes" | awk '$2!=777' | wc -l | tr -d ' ') == 0 ]] && ok "shared folders are 0777 without sticky bit" || bad "mode differs"
# catalog pod: uid, rw, NFS
out=$(KI exec "$p0" -- sh -c 'id -u; t=/var/lib/streamscope/uploads/.si5-w$$; touch $t && rm $t && echo WRITE-OK; t=/var/lib/streamscope/.staging/.si5-w$$; touch $t && rm $t && echo STAGING-OK; grep -c " /var/lib/streamscope nfs4 rw" /proc/mounts; ls /var/lib/streamscope/config 2>&1 | head -1')
echo "$out" | grep -q '^10001$' && echo "$out" | grep -q WRITE-OK && echo "$out" | grep -q STAGING-OK && ok "catalog pod: uid 10001 writes uploads/ and .staging on si-media (NFS rw)" || { bad "catalog pod write access"; echo "$out"; }
echo "$out" | grep -qi "no such file" && ok "catalog pod does not see legacy-core-data (config/ absent)" || bad "catalog pod sees config/"
# readers read-only
for d in media-inspector-api ts-analysis-api pq-api media-batch-api; do
  o=$(KI exec deploy/$d -- sh -c 'touch /var/lib/streamscope/uploads/.si5-ro 2>&1 | head -1' 2>&1); echo "$o" | grep -qi 'read-only' && ok "$d: si-media read-only" || bad "$d: si-media writable? $o"
done
# 5. media_dirs
md=$(LX python -c "import json;print(json.dumps(json.load(open('/var/lib/streamscope/config/config.json')).get('media_dirs')))")
[[ "$md" == "[]" ]] && ok "staging media_dirs = []" || bad "media_dirs=$md"
env=$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="CAT_MEDIA_DIRS")].value}'); [[ "$env" == "[]" ]] && ok "CAT_MEDIA_DIRS=[]" || bad "CAT_MEDIA_DIRS=$env"
# 4. pip freeze equal
KI exec deploy/legacy-core -c legacy-core -- python -m pip freeze 2>/dev/null | sort > $W/l.txt
KI exec deploy/media-catalog-api -c media-catalog-api -- python -m pip freeze 2>/dev/null | sort > $W/c.txt
d=$(comm -13 $W/l.txt $W/c.txt | grep -v "media.catalog\|streamscope\|psycopg\|typing.extensions" | tr '\n' ' '); d2=$(comm -23 $W/l.txt $W/c.txt | grep -v "streamscope\|^-e" | tr '\n' ' ')
echo "  only in catalog: $d | only in legacy: $d2 ($(wc -l < $W/l.txt | tr -d ' ') legacy pins)"
[[ -z "$d" ]] && ok "no catalog pin differs from the legacy-core freeze (except psycopg and the service itself)" || bad "freeze differences: $d"
# health / ready
for p in $(cat_pods); do r=$(KI exec "$p" -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/readyz').read().decode())"); echo "$r" | grep -q ready && ok "$p /readyz ready" || bad "$p /readyz $r"; done
st=$(KI exec "$p0" -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/internal/status').read().decode())"); echo "  status: $(echo "$st" | cut -c1-300)"
iu=$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="CAT_INUSE_URLS")].value}'); echo "  CAT_INUSE_URLS=$iu"
[[ "$iu" == *ts-analysis-api* ]] && ok "in-use checker: ts-analysis" || bad "CAT_INUSE_URLS=$iu"
rm -rf $W
finish
