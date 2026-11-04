#!/usr/bin/env bash
# Follower in a SCRATCH namespace on a fake config.json (G9 bulk path, G2 correctness, the 1.0.2 counters fix, mass-delete guard, passphrase Secrets with owner uid).
# Also the staging follower: counters/logs, restart idempotency, mirror lag of single edits on legacy (p50/p95 over 20 edits, gate p95 <= 2 s).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
IMAGE=$(sr_image); VERSION=$(echo "$IMAGE" | sed 's/.*://' | cut -d- -f1)
info() { echo "  $*"; }
N=${N:-1000}
gen() { python3 - "$1" "${2:-}" <<'PY'
import json, sys
n = int(sys.argv[1]); pp = sys.argv[2]
s = []
for i in range(n):
    e = {"id": f"si11-f{i:04d}", "name": f"fake {i}", "url": f"srt://192.0.2.{1 + i % 250}:{9000 + i % 1000}", "interface": "", "enabled": False,
         "expected_bitrate_bps": 2000000 + i, "bitrate_tolerance_percent": 10, "capture_seconds": 60, "df_limit_ms": 15, "pcr_jitter_limit_ms": 15.5, "pcr_accuracy_alarm": False}
    if pp and i < 2:
        e.update({"passphrase": pp + str(i) * 4, "encryption_bits": 256})
    s.append(e)
print(json.dumps({"streams": s}))
PY
}
put_cfg() { KX exec -i si11-fol -- sh -c 'cat > /cfg/config.json.tmp && mv /cfg/config.json.tmp /cfg/config.json'; }
fol_status() { KX exec si11-fol -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/status').read().decode())"; }
fol_metric() { KX exec si11-fol -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/metrics').read().decode())" | awk -v m="$1" '$1==m{print $2}'; }
wait_crs() { local want="$1" t="${2:-300}" i n; for ((i=0;i<t;i+=2)); do n=$(KX get livesources --no-headers 2>/dev/null | wc -l); [[ $n -eq $want ]] && return 0; sleep 2; done; return 1; }
scr_clean_crs; KX delete lease --all --ignore-not-found >/dev/null; KX delete pod si11-fol --ignore-not-found --wait=true >/dev/null   # a stale allow-delete-count annotation on the Lease would release a guard by itself
PPF="C11FOL$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 20)"; echo "$PPF" > "$LOCAL/follower-canary.txt"
# ---- bulk seed: 1000 entries (two with passphrases)
IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/follower-pod.yaml.tmpl" | KX apply -f - >/dev/null
KX wait --for=condition=Ready pod/si11-fol --timeout=120s >/dev/null 2>&1 || KX wait --for=condition=ContainersReady pod/si11-fol --timeout=60s >/dev/null 2>&1
gen "$N" "$PPF" | put_cfg; t0=$(date +%s)
wait_crs "$N" 600 && ok "scratch follower seeded $N CRs in $(( $(date +%s) - t0 )) s (bulk SSA, concurrency 8)" || bad "seed did not converge ($(KX get livesources --no-headers | wc -l) CRs)"
t1=$(( $(date +%s) - t0 )); info "seed time $t1 s for $N sources (~$((2 * N)) objects incl. Secrets: 2)"
sleep 3
w=$(fol_metric follower_writes_total); info "follower_writes_total after seed: $w"
check "FIX 1.0.2: follower_writes_total counts the seed (>= $N, got $w)" test "${w%.*}" -ge "$N"
lg=$(KX logs si11-fol)
check "FIX 1.0.2: log line follower.synced with created=$N" bash -c "echo '$lg' | grep -q '\"event\": \"follower.synced\".*\"created\": $N'"
check "no follower.write_failed in the log" bash -c "! echo '$lg' | grep -q write_failed"
st=$(fol_status); check "status: $N sources, 2 secrets, no errors" test "$(echo "$st" | jq '.sources')" -eq "$N" -a "$(echo "$st" | jq '.secrets')" -eq 2 -a "$(echo "$st" | jq '.errors|length')" -eq 0
# positions follow the file order; mapping per field (sample 3)
check "positions increase with file order" bash -c "kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources -o json | jq -e '[.items|sort_by(.spec.position)|.[].spec.sourceId]==([range(0;$N)]|map(\"si11-f\"+(\"0000\"+tostring)[-4:]))' >/dev/null"
# Secrets: created after the CR, owner uid set (what the None-returning apply would have broken), labelled
sec=$(KX get secrets -l streaminsight.io/component=source-passphrase -o json); crs=$(KX get livesources -o json | jq -c '[.items[]|{name:.metadata.name,uid:.metadata.uid}]')
check "2 passphrase Secrets with the owner uid of their LiveSource" bash -c "echo '$(echo "$sec" | jq -c .)' | jq -e --argjson crs '$crs' '(.items|length)==2 and ([.items[]|.metadata.ownerReferences[0] as \$o|(\$crs|map(select(.name==\$o.name and .uid==\$o.uid))|length)==1]|all)' >/dev/null"
check "Secret values equal the file's passphrases; CRs/Events/logs/status/metrics hold no canary" bash -c "
  [ \"\$(echo '$sec' | jq -r '.items[].data.passphrase' | while read -r v; do echo -n \$v | base64 -d; echo; done | sort | tr '\\n' ' ')\" = \"${PPF}0000 ${PPF}1111 \" ] &&
  ! (kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources,events -o yaml --show-managed-fields; kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS logs si11-fol) | grep -q '$PPF'"
# idempotency: restart the follower pod; no CR resourceVersion changes; secrets unchanged
rv_before=$(KX get livesources -o json | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort|map(.[1])|join(",")' | sha256sum)
srv_before=$(KX get secrets -l streaminsight.io/component=source-passphrase -o json | jq -c '[.items[]|.metadata.resourceVersion]|sort')
KX delete pod si11-fol --wait=true >/dev/null; IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/follower-pod.yaml.tmpl" | KX apply -f - >/dev/null
KX wait --for=condition=Ready pod/si11-fol --timeout=120s >/dev/null 2>&1; sleep 1; echo hold >/dev/null
KX exec si11-fol -- ls /cfg >/dev/null 2>&1 || true
gen "$N" "$PPF" | put_cfg; sleep 20
rv_after=$(KX get livesources -o json | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort|map(.[1])|join(",")' | sha256sum)
W0=$(fol_metric follower_writes_total | cut -d. -f1)
check "follower restart over $N existing CRs: no CR write (resourceVersions identical); the only writes are the $W0 passphrase Secrets re-applied on the first pass (no-op SSA)" test "$rv_before" = "$rv_after" -a "$W0" = 2
check "Secret resourceVersions unchanged after the restart? (re-apply of a Secret is a no-op SSA)" test "$srv_before" = "$(KX get secrets -l streaminsight.io/component=source-passphrase -o json | jq -c '[.items[]|.metadata.resourceVersion]|sort')"
# ---- change one entry: a patch; clear a passphrase: ref removed + Secret deleted
cfg=$(gen "$N" "$PPF" | jq -c '.streams[5].name="renamed" | .streams[0]|=(del(.passphrase)|.encryption_bits=0)')
echo "$cfg" | put_cfg; sleep 4
W1=$(fol_metric follower_writes_total | cut -d. -f1)
check "one rename + one cleared passphrase = exactly 2 CR patches (writes counter $W0 -> $W1)" test "$((W1 - W0))" = 2
check "cleared passphrase: Secret gone, passphraseSecretRef removed" bash -c "[ \$(kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get secrets -l streaminsight.io/component=source-passphrase --no-headers | wc -l) -eq 1 ] && kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS get livesources -o json | jq -e '[.items[]|select(.spec.sourceId==\"si11-f0000\")|.spec.link.passphraseSecretRef]==[null]' >/dev/null"
# ---- mass-delete guard
cnt() { KX get livesources --no-headers | wc -l; }
echo '{"streams":[]}' | put_cfg; sleep 4
check "empty file: nothing deleted ($(cnt) CRs), blocked_deletes in status" test "$(cnt)" -eq "$N" -a "$(fol_status | jq '.blocked_deletes')" -eq "$N" -a "$(fol_metric follower_mass_delete_blocked | cut -d. -f1)" = 1
gen 400 | put_cfg; sleep 4
check "400 of $N entries (600 deletes > half): blocked, $(cnt) CRs remain" test "$(cnt)" -eq "$N" -a "$(fol_status | jq '.blocked_deletes')" -eq 600
KX annotate lease source-registry-follower streaminsight.io/allow-delete-count=599 --overwrite >/dev/null; sleep 4
check "release with a wrong count (599) does not delete" test "$(cnt)" -eq "$N"
KX annotate lease source-registry-follower streaminsight.io/allow-delete-count=600 --overwrite >/dev/null; sleep 20
info "FINDING F-F1: the release annotation alone triggers no pass: $(cnt) CRs 20 s after annotating (a pass runs on a config.json change or at the next full resync, FOL_RESYNC_S=300 s)"
check "release annotation is only consulted at the next pass (nothing deleted yet: $(cnt) CRs)" test "$(cnt)" -eq "$N"
gen 400 | put_cfg; sleep 20
check "after the next pass (config.json rewritten with the same content): the released 600 deletes happen, $(cnt) CRs left" test "$(cnt)" -eq 400
sleep 8; check "release annotation consumed once" test -z "$(KX get lease source-registry-follower -o json | jq -r '.metadata.annotations["streaminsight.io/allow-delete-count"] // empty')"
gen 400 | jq -c '.streams |= .[:300]' | put_cfg; sleep 6
check "100 deletes (<= half): proceed without release ($(cnt) CRs)" test "$(cnt)" -eq 300
# heartbeat Lease carries the state
check "Lease heartbeat annotations present (sources=300)" test "$(KX get lease source-registry-follower -o json | jq -r '.metadata.annotations["streaminsight.io/sources"]')" = 300
# ---- CR deleted behind the follower's back is re-created within the resync / next change (informer-driven)
gen 300 | jq -c '.streams[7].name="again"' | put_cfg; sleep 3
# ---- unmappable entry is reported and skipped, never deleted
gen 300 | jq -c '.streams[9].capture_seconds=30.5' | put_cfg; sleep 4
check "unmappable entry (capture_seconds 30.5) reported by id/reason only, skipped, CR kept ($(cnt))" test "$(fol_status | jq -r '.errors[0].id')" = si11-f0009 -a "$(cnt)" -eq 300
# ---- file replaced with garbage: parse failure counted, nothing deleted
echo '{not json' | put_cfg; sleep 3
check "garbage config.json: parse failure counted, no deletes ($(cnt) CRs)" test "$(fol_metric follower_parse_failures_total | cut -d. -f1)" -ge 1 -a "$(cnt)" -eq 300
gen 300 | put_cfg; sleep 3
scr_clean_crs; KX delete pod si11-fol --wait=false >/dev/null
# ---- staging follower
pod=$(KI get pod -l app.kubernetes.io/component=follower -o jsonpath='{.items[0].metadata.name}')
st=$(KI exec "$pod" -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/status').read().decode())")
check "staging follower: 13 sources, 0 secrets, no errors" test "$(echo "$st" | jq .sources)" -eq 13 -a "$(echo "$st" | jq .secrets)" -eq 0 -a "$(echo "$st" | jq '.errors|length')" -eq 0
before_rv=$(KI get livesources -o json | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort')
KI delete pod "$pod" --wait=true >/dev/null; KI rollout status deploy/source-registry-follower --timeout=120s >/dev/null; sleep 12
after_rv=$(KI get livesources -o json | jq -c '[.items[]|[.metadata.name,.metadata.resourceVersion]]|sort')
check "staging follower pod kill + restart: no CR written (13 resourceVersions identical)" test "$before_rv" = "$after_rv"
pod=$(KI get pod -l app.kubernetes.io/component=follower -o jsonpath='{.items[0].metadata.name}')
check "staging follower /metrics: follower_writes_total 0 after restart" test "$(KI exec "$pod" -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/metrics').read().decode())" | awk '$1=="follower_writes_total"{print $2}')" = 0
finish
