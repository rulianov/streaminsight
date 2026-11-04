#!/usr/bin/env bash
# G9: 1,000 sources through the scratch PRIMARY registry: import/apply time, export and list latency, informer = kubectl, API-server write latency (apiserver histograms), k3s server CPU (ssh top), registry RSS.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
N=${N:-1000}
scr_clean_crs; scr_registry_up && ok "scratch primary registry installed" || { bad "scratch registry"; finish; exit 1; }
hist() { K get --raw /metrics 2>/dev/null | grep -E 'apiserver_request_duration_seconds_(bucket|count)\{[^}]*resource="livesources"[^}]*verb="APPLY"|apiserver_request_duration_seconds_(bucket|count)\{[^}]*verb="APPLY"[^}]*resource="livesources"' ; }
hist > "$LOCAL/h0.txt"
ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "top -b -n 8 -d 1 | grep -E ' k3s| containerd ' " > "$LOCAL/k3s-top.txt" 2>/dev/null & TOPPID=$!; sleep 2
top_start
out=$(drv d_scale.py "$R5_URL" "$N" 2>&1); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
top_stop; wait $TOPPID 2>/dev/null
hist > "$LOCAL/h1.txt"
python3 - "$LOCAL/h0.txt" "$LOCAL/h1.txt" <<'PY'
import re, sys
def load(p):
    b, c = {}, 0.0
    for l in open(p):
        m = re.match(r'apiserver_request_duration_seconds_(bucket|count)\{(.*)\} ([0-9.e+]+)', l.strip())
        if not m: continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"', m.group(2))); v = float(m.group(3))
        if m.group(1) == "bucket": b[float(labels["le"]) if labels["le"] != "+Inf" else 1e9] = b.get(float(labels["le"]) if labels["le"] != "+Inf" else 1e9, 0) + v
        else: c += v
    return b, c
b0, c0 = load(sys.argv[1]); b1, c1 = load(sys.argv[2])
n = c1 - c0
if n <= 0: print(f"  apiserver APPLY livesources: no samples ({n})"); sys.exit(0)
d = {le: b1.get(le, 0) - b0.get(le, 0) for le in sorted(b1)}
p99 = next((le for le, v in d.items() if v >= 0.99 * n), None); p50 = next((le for le, v in d.items() if v >= 0.5 * n), None)
print(f"  apiserver APPLY livesources during the run: {int(n)} requests, p50 <= {p50} s, p99 <= {p99} s (histogram upper bounds)")
PY
echo "  k3s/containerd CPU samples (top, 2 s): $(awk '{print $9}' "$LOCAL/k3s-top.txt" 2>/dev/null | sort -n | tail -3 | tr '\n' ' ') (peak %CPU of one core; k3s RSS $(awk '/ k3s/{print $6}' "$LOCAL/k3s-top.txt" 2>/dev/null | tail -1))"
check "informer equals kubectl: $N CRs by name (registry list vs API server)" bash -c "diff <(kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources -o json | jq -r '.items[].spec.sourceId' | sort) <(kubectl --kubeconfig=$KUBECONFIG -n $STG_NS exec si11-drv -- python -I -c \"
import sys,json;sys.path.insert(0,'/work')
from lib11 import *
print('\n'.join(sorted(s['id'] for s in req('$R5_URL','GET','/v1/sources').json()['sources'])))\") >/dev/null"
info "registry pods (scratch): $(KX top pods --no-headers 2>/dev/null | tr -s ' ' | tr '\n' ';')"
info "peak during the run: registry $(top_peak 'source-registry-api')"
check "journal Secret not left behind; writer Lease present" test -z "$(KX get secret source-registry-journal --ignore-not-found -o name)" -a -n "$(KX get lease source-registry-writer --ignore-not-found -o name)"
rm -f "$LOCAL"/h0.txt "$LOCAL"/h1.txt
scr_clean_crs; scr_registry_down
finish
