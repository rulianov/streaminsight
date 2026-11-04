#!/usr/bin/env bash
# Remove everything the cycle 11 tests created and prove the 13 original inputs are unchanged.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
info() { echo "  $*"; }
tools_up >/dev/null 2>&1
routes_off >/dev/null 2>&1; check "routes are OFF" test -z "$(routes_state)"
# scratch inputs in staging legacy (through L), probe CRs, captures
KS exec si11-drv -- python -I -c "
import sys;sys.path.insert(0,'/work')
from lib11 import *
n=purge_scratch(L);print('removed',n,'si11 inputs from staging legacy');sys.exit(0)" 2>&1 | sed 's/^/  /'
K -n "$ING_NS" delete livesource -l app.kubernetes.io/name=si11-scratch-cr --ignore-not-found >/dev/null 2>&1
KI delete secret si11-t0-plain si11-t0-victim si11-t0-labelled --ignore-not-found >/dev/null 2>&1
drv_checks d_cleancaps.py "$(cat "$LOCAL/run-start.txt" 2>/dev/null || echo 0)"
# scratch namespace: releases, pods, policies, CRs, secrets, leases, config maps
scr_down; sleep 3
check "scratch namespace is empty of test objects" test -z "$(KX get pods,deploy,svc,netpol,cm,sa,role,rolebinding,livesources,secrets,leases --no-headers 2>/dev/null | grep -v -e 'kube-root-ca.crt' -e '^serviceaccount/default' -e 'secret/sh.helm' | head -1)" 
# tools pods
KS delete pod si11-drv si11-nats --ignore-not-found --wait=true >/dev/null 2>&1
rm -f "$LOCAL/prod-inputs.xlsx" "$LOCAL/prod-inputs.xls" "$LOCAL/g5-canaries.txt" "$LOCAL/follower-canary.txt" "$LOCAL/hdr.txt" && ok "git-ignored production export files and canary files deleted from $LOCAL"
# ---- the 13 originals
tools_up >/dev/null 2>&1
out=$(KS exec -i si11-drv -- sh -c 'cat > /work/before.json' < "$LOCAL/before-rows.json" 2>&1; drv d_snapshot.py compare /work/before.json 2>&1); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'
PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
h=$(config_hash); b=$(cat "$LOCAL/before-hash.txt"); set -- $h; hr=$1 he=$2; set -- $b; br=$1 be=${2:-}
if [[ "$be" == ?*[0-9a-f] && ${#be} -eq 64 ]]; then check "effective hash of config.json's streams (defaults applied) equals the BEFORE value: all 16 fields of all 13 inputs identical" test "$he" = "$be"; else info "(the BEFORE file has no effective hash: only the export-row comparison above proves equality)"; fi
check "raw hash of config.json's stream list (stored dict forms) equals the BEFORE hash: ${hr:0:12} vs ${br:0:12}" test "$hr" = "$br"
check "13 LiveSource CRs, none with a leftover si11 source" test "$(KI get livesources --no-headers | wc -l)" -eq 13 -a "$(KI get livesources -o json | jq '[.items[]|select(.spec.sourceId|startswith("si11"))]|length')" -eq 0
check "no passphrase Secrets in $ING_NS" test "$(KI get secrets -l streaminsight.io/component=source-passphrase --no-headers | wc -l)" -eq 0
KS delete pod si11-drv si11-nats --ignore-not-found --wait=false >/dev/null 2>&1
finish
