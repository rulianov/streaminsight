#!/usr/bin/env bash
# G6: passphrase leak scan with canaries through the gateway W (routes ON briefly): responses, headers, exports (xls/xlsx incl. unzipped XML), CR YAML incl. managedFields,
# Events, logs (registry API pods, follower, probe-gateway, traefik, legacy-core), a NATS '>' capture, /metrics, mirror state. The canary may exist ONLY in legacy's own config file
# (while the inputs exist) and in the data.passphrase of the matching labelled Secret (one per canary, owner reference, no last-applied annotation).
source "$(dirname "$0")/common.sh"
tools_up && nats_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
D="$LOCAL/leak"; rm -rf "$D"; mkdir -p "$D"
python3 "$CDIR/leak_scan.py" --selftest | sed 's/^/  /' ; python3 "$CDIR/leak_scan.py" --selftest >/dev/null && ok "scanner positive control: finds plain, percent-encoded and base64 (3 alignments) forms" || bad "scanner self-test"
rnd() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"; }
C1="C11LEAK$(rnd 25)"; C2="C11L$(rnd 4)"; C3="C11LEAK$(rnd 21)"; C4="C11L$(rnd 6)"; C5="C11LEAK$(rnd 25)"; C6="C11LEAK$(rnd 12)"
printf '%s\n' "$C1" "$C2" "$C3" "$C4" "$C5" "$C6" > "$D/canaries.txt"; chmod 600 "$D/canaries.txt"
trap 'routes_off >/dev/null 2>&1' EXIT
KS exec si11-drv -- sh -c 'rm -f /work/leak-resp.bin'; KS exec si11-nats -- sh -c 'rm -f /work/nats.jsonl'
bg_nats() { K -n "$STG_NS" exec si11-nats -- sh -c "rm -f /work/natscap.done; (python -I /work/d_natscap.py $1 /work/nats.jsonl > /work/natscap.out 2>&1; echo done > /work/natscap.done) >/dev/null 2>&1 &"; }
bg_nats 150
sleep 3; T0=$(date -u +%Y-%m-%dT%H:%M:%SZ)
routes_on && ok "routes ON for the scan window" || bad "routes on"
for i in $(seq 40); do [[ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$GATEWAY_URL/v1/sources")" == 200 ]] && break; sleep 1; done
out=$(drv d_leak.py ops1 "$C1" "$C2" "$C3" "$C4" "$C5" "$C6" 2>&1); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
sleep 4
# ---- state dumps while the inputs exist
KI get livesources -o yaml --show-managed-fields > "$D/crs-ingest.yaml"
K get events -A -o yaml > "$D/events.yaml"
KI get secrets -o json | jq 'del(.items[].data)' > "$D/secrets-metadata.json"          # Secrets WITHOUT data (their data legitimately holds the canaries)
KI get secrets -l streaminsight.io/component=source-passphrase -o json > "$D/.passphrase-secrets.json"
KI get cm,svc,deploy,pods,leases -o yaml --show-managed-fields > "$D/ingest-objects.yaml"
KS get cm,svc,deploy,pods,httproute -o yaml > "$D/staging-objects.yaml"
for p in $(KS get pods -l app.kubernetes.io/name=source-registry,app.kubernetes.io/component=api -o jsonpath='{.items[*].status.podIP}'); do
  KS exec si11-drv -- python -I -c "import urllib.request as u;print(u.urlopen('http://$p:8080/metrics').read().decode());print(u.urlopen('http://$p:8080/v1/sources/-/mirror').read().decode())" >> "$D/metrics-api.txt"; done
fp=$(KI get pod -l app.kubernetes.io/component=follower -o jsonpath='{.items[0].metadata.name}')
KI exec "$fp" -- python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8080/metrics').read().decode());print(u.urlopen('http://127.0.0.1:8080/status').read().decode())" > "$D/metrics-follower.txt"
KI get lease source-registry-follower -o yaml --show-managed-fields >> "$D/metrics-follower.txt"
# ---- Secrets (admin view): exactly one per canary, owner reference, no last-applied annotation
sec="$D/.passphrase-secrets.json"
vals=$(jq -r '.items[].data.passphrase' "$sec" | while read -r v; do echo -n "$v" | base64 -d; echo; done | sort | tr '\n' ' ')
want=$(printf '%s\n' "$C2" "$C3" "$C4" "$C5" | sort | tr '\n' ' ')
check "Secrets: exactly one per live canary (C2 C3 C4 and the EDITED value C5; C1 was replaced), values equal" test "$vals" = "$want"
check "each Secret has an owner reference to its LiveSource and no last-applied-configuration annotation" test "$(jq '[.items[]|(.metadata.ownerReferences|length==1) and (.metadata.annotations//{}|has("kubectl.kubernetes.io/last-applied-configuration")|not)]|all' "$sec")" = true
check "Secrets are labelled streaminsight.io/component=source-passphrase and typed Opaque" test "$(jq '[.items[]|.type=="Opaque"]|all' "$sec")" = true
check "CR spec.url has no passphrase=/secret= (lk3, lk4)" bash -c "! grep -q -e 'passphrase=' -e 'secret=' '$D/crs-ingest.yaml'"
# positive control: legacy's own store holds the canaries (counts only)
cnt=$(KI exec "$fp" -- python -c "
import sys
d=open('/legacy/config/config.json').read()
print(' '.join(str(d.count(c)) for c in sys.argv[1:]))" "$C1" "$C2" "$C3" "$C4" "$C5" "$C6" 2>/dev/null)
info "occurrences in legacy's config.json (C1..C6; positive control, legacy's own store): $cnt"
check "positive control: legacy's config.json holds C2 C3 C4 C5 (once each) and not C1 (replaced) nor C6 (rejected)" test "$cnt" = "0 1 1 1 1 0"
# ---- second half and logs
out=$(drv d_leak.py ops2 "$C1" "$C2" "$C3" "$C4" "$C5" "$C6" 2>&1); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
sleep 5
check "Secrets garbage-collected with their LiveSources" test "$(KI get secrets -l streaminsight.io/component=source-passphrase --no-headers | wc -l)" -eq 0
for p in $(KS get pods -l 'app.kubernetes.io/name in (source-registry,probe-gateway)' -o name); do KS logs "$p" --since-time="$T0" >> "$D/logs-staging.txt" 2>&1; done
for p in $(KI get pods -l app.kubernetes.io/name=source-registry -o name); do KI logs "$p" --since-time="$T0" >> "$D/logs-follower.txt" 2>&1; done
KI logs deploy/legacy-core --since-time="$T0" > "$D/logs-legacy.txt" 2>&1
for p in $(K -n kube-system get pods -l app.kubernetes.io/name=traefik -o name); do K -n kube-system logs "$p" --since-time="$T0" >> "$D/logs-traefik.txt" 2>&1; done
K get events -A -o yaml > "$D/events-after.yaml"
info "log sizes (lines): staging $(wc -l < "$D/logs-staging.txt"), follower $(wc -l < "$D/logs-follower.txt"), legacy $(wc -l < "$D/logs-legacy.txt"), traefik $(wc -l < "$D/logs-traefik.txt")"
# NATS capture
for i in $(seq 40); do [[ -n "$(KS exec si11-nats -- sh -c 'cat /work/natscap.done 2>/dev/null')" ]] && break; sleep 5; done
KS exec si11-nats -- cat /work/nats.jsonl > "$D/nats.jsonl" 2>/dev/null; info "NATS capture: $(KS exec si11-nats -- cat /work/natscap.out | tail -1), $(wc -l < "$D/nats.jsonl") lines (subjects: $(jq -r .s "$D/nats.jsonl" 2>/dev/null | cut -d. -f1-3 | sort | uniq -c | sort -rn | head -4 | tr '\n' ';'))"
# NATS payloads are base64 in the capture: decode to raw for the scan
python3 - "$D/nats.jsonl" "$D/nats-raw.bin" <<'PY'
import base64, json, sys
with open(sys.argv[2], "wb") as out:
    for line in open(sys.argv[1]):
        m = json.loads(line); out.write(m["s"].encode() + b"\n" + json.dumps(m["h"]).encode() + b"\n" + base64.b64decode(m["d"]) + b"\n")
PY
KS exec si11-drv -- cat /work/leak-resp.bin > "$D/responses.bin"
routes_off && trap - EXIT; ok "routes OFF again"
info "scanned artefacts: $(ls "$D" | grep -v -e canaries -e '^\.' | tr '\n' ' ')"
hits=$(cd "$D" && python3 "$CDIR/leak_scan.py" canaries.txt responses.bin crs-ingest.yaml events.yaml events-after.yaml secrets-metadata.json ingest-objects.yaml staging-objects.yaml metrics-api.txt metrics-follower.txt logs-staging.txt logs-follower.txt logs-legacy.txt logs-traefik.txt nats-raw.bin nats.jsonl)
check "NO canary (plain, percent-encoded, base64 x3) in: responses+headers+exports, CR YAML with managedFields, Events (before/after), Secret metadata, objects, /metrics, mirror, follower Lease, logs of API/follower/gateway/legacy-core/traefik, NATS capture" test -z "$hits" 
[[ -n "$hits" ]] && echo "$hits" | sed 's/^/  HIT: /'
sz=$(wc -c < "$D/responses.bin"); info "responses scanned: $sz bytes, $(grep -c '^=== ' "$D/responses.bin") responses"
# the collected response blob is also scanned with the Secret dump as a positive control (must hit)
pc=$(cd "$D" && python3 "$CDIR/leak_scan.py" canaries.txt .passphrase-secrets.json | wc -l); check "positive control: the same scan finds the canaries (base64 form) in the Secret dump" test "$pc" -ge 4
rm -rf "$D"; ok "scan artefacts and canaries deleted"
check "routes are OFF at the end" test -z "$(routes_state)"
finish
