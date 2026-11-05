#!/usr/bin/env bash
# Gate F (design 11.2). Dependencies are made unreachable with NetworkPolicies that select ONLY scratch pods / the synthetic probe via the label si12-blackhole (never the 13 shadow probes,
# never the shared services). ts-analysis, scte35-service and the other cycle 8 soak parts are not touched (only egress FROM our pod is dropped).
# Usage: 11-failure-modes.sh f1 | f1probe | f2 | f34 | f5
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
SYN=$(synth_cr); IMG=$(probe_image)
netpol() {  # netpol <name> <label value> <except cidrs comma list>
  local ex; ex=$(echo "$3" | sed 's/[^,]*/"&"/g')
  cat <<YAML | K -n "${NP_NS:-$ING_NS}" apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: $1, labels: { app.kubernetes.io/name: si12-scratch } }
spec:
  podSelector: { matchLabels: { si12-blackhole: "$2" } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $ex ] } } ]
YAML
}
svc_ip() { K -n "$1" get svc "$2" -o jsonpath='{.spec.clusterIP}'; }
pod_ips() { K -n "$1" get pods -l "$2" -o jsonpath='{range .items[*]}{.status.podIP}{"\n"}{end}' | sed 's|$|/32|' | paste -sd, -; }
NATS_EX="$(svc_ip $DATA_NS nats)/32,$(pod_ips $DATA_NS app.kubernetes.io/name=nats)"
snap() { drv d_snap.py "$1"; }
j() { echo "$1" | jq -r "$2"; }
case "${1:-f1}" in
f1)   # gateway side: scratch gateway pod built from the live Deployment's pod template (same ServiceAccount, no new RBAC), label si12-blackhole=gw
  KS get deploy probe-gateway -o json | jq '{apiVersion:"v1",kind:"Pod",metadata:{name:"si12-gw",labels:{"app.kubernetes.io/name":"si12-scratch-gw","streaminsight.io/fixture":"cycle12-scratch","si12-blackhole":"gw"}},spec:(.spec.template.spec|.terminationGracePeriodSeconds=2)}' | KS apply -f - >/dev/null
  KS wait --for=condition=Ready pod/si12-gw --timeout=120s >/dev/null && ok "scratch probe-gateway 1.1.0 pod ready" || { bad "scratch gateway"; finish; exit 1; }
  GIP=$(KS get pod si12-gw -o jsonpath='{.status.podIP}'); sleep 3
  drv_checks d_f1.py baseline "$GIP" c12-synth-srt
  NP_NS=$STG_NS netpol si12-gw-nats gw "$NATS_EX"; t0=$(date +%s); sleep 3
  drv_checks d_f1.py blackhole "$GIP" c12-synth-srt
  while (( $(date +%s) - t0 < 40 )); do sleep 2; done
  drv_checks d_f1.py stale "$GIP" c12-synth-srt
  drv_checks d_f1.py legacy "$GIP" c12-synth-srt
  KI delete netpol si12-gw-nats >/dev/null 2>&1; KS delete netpol si12-gw-nats >/dev/null 2>&1; sleep 2
  drv_checks d_f1.py recovered "$GIP" c12-synth-srt
  KS delete pod si12-gw --wait=false >/dev/null; KS delete netpol si12-gw-nats --ignore-not-found >/dev/null
  ;;
f1probe)   # probe side: NATS blackholed for 5 min on the synthetic probe; reception must continue
  P=probe-$SYN; KI label pod "$P" si12-blackhole=probe --overwrite >/dev/null
  b=$(snap "$SYN"); echo "  before: $b" | cut -c1-200
  rc0=$(KI get pod "$P" -o jsonpath='{.status.containerStatuses[0].restartCount}')
  netpol si12-probe-nats probe "$NATS_EX"; tb=$(date +%s); echo "  [$(date -u +%T)] NATS blackholed for the synthetic probe (5 min)"; sleep 300
  KI delete netpol si12-probe-nats >/dev/null; te=$(date +%s)
  for i in $(seq 1 40); do a=$(snap "$SYN"); [[ "$(j "$a" '.age')" != null && "$(j "$a" '.age')" < 5 ]] 2>/dev/null && break; sleep 2; done
  rec=$(( $(date +%s) - te )); echo "  after: $a" | cut -c1-260; echo "  first fresh KV value $rec s after unblocking"
  [[ "$(j "$a" .boot)" == "$(j "$b" .boot)" && "$(j "$a" .pid)" == "$(j "$b" .pid)" ]] && ok "same boot and receiver pid: the probe never restarted" || bad "boot/pid changed"
  rc1=$(KI get pod "$P" -o jsonpath='{.status.containerStatuses[0].restartCount}'); [[ "$rc0" == "$rc1" ]] && ok "container restartCount unchanged ($rc1)" || bad "restartCount $rc0 -> $rc1"
  python3 - "$(j "$b" .packets)" "$(j "$a" .packets)" "$(j "$b" .bps)" "$(( $(date +%s) - tb ))" <<'PY' && ok "packets counter kept growing through the outage (reception continued)" || bad "packet counter did not grow as expected"
import sys
p0, p1, bps, dt = float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
exp = bps / 8 / 188 * dt
print(f"  packets grew by {p1 - p0:.0f}, expected about {exp:.0f} over {dt:.0f} s")
sys.exit(0 if (p1 - p0) > 0.9 * exp else 1)
PY
  [[ "$(j "$a" .publisher_drops)" -gt 0 ]] && ok "publisher_drops counted ($(j "$a" .publisher_drops))" || bad "publisher_drops not counted"
  [[ $rec -le 30 ]] && ok "telemetry/KV fresh again $rec s after unblocking (<= 30 s)" || bad "recovery took $rec s"
  KI label pod "$P" si12-blackhole- >/dev/null
  ;;
f2)   # NATS unreachable at pod start (PROBE_NATS_URL points at an unroutable address; a NetworkPolicy would race the first connect): receiving must start within 10 s anyway
  "$PY" "$CDIR/scratch_pod.py" c12-f2 c12-f2 --like ls-la-b737ca7ee5 --env PROBE_NATS_URL=nats://192.0.2.1:4222 --apply; ts=$(date +%s)
  KI wait --for=condition=Ready pod/probe-c12-f2 --timeout=90s >/dev/null
  while (( $(date +%s) - ts < 10 )); do sleep 0.5; done
  tk() { KI exec -i probe-c12-f2 -- sh -s <<'EOS'
for d in /proc/[0-9]*; do tr '\0' ' ' < $d/cmdline 2>/dev/null | grep -q spawn_main && { echo $(( $(cut -d' ' -f14 $d/stat) + $(cut -d' ' -f15 $d/stat) )); break; }; done
EOS
  }
  t1=$(tk); sleep 5; t2=$(tk); sleep 5; t3=$(tk)
  echo "  receiver child CPU ticks at +10 s: $t1, +15 s: $t2, +20 s: $t3 (a 10 Mb/s receiver uses about 15 ticks/s)"
  [[ -n "$t1" && $((t2-t1)) -ge 25 && $((t3-t2)) -ge 25 ]] && ok "F2: with NATS unreachable the receiver is busy receiving from +10 s on ($((t2-t1)) and $((t3-t2)) ticks per 5 s)" || bad "F2: receiver idle ($t1 $t2 $t3)"
  KI logs probe-c12-f2 | tail -4 | cut -c1-220 | sed 's/^/  log: /'
  KI exec probe-c12-f2 -- sh -c 'ls -l --time-style=+%s /run/si-probe/heartbeat; date +%s' | tr '\n' ' ' | sed 's/^/  heartbeat file and now: /'; echo
  [[ "$(KI get pod probe-c12-f2 -o jsonpath='{.status.containerStatuses[0].restartCount}')" == 0 ]] && ok "F2: no container restart (the watchdog does not fire because of an unreachable bus)" || bad "F2: restarted"
  "$PY" "$CDIR/scratch_pod.py" c12-f2 x --delete ;;
f34)   # ts-analysis / media-catalog unreachable FROM the synthetic probe only
  P=probe-$SYN; TS_EX="$(svc_ip $ING_NS ts-analysis-api)/32,$(pod_ips $ING_NS app.kubernetes.io/name=ts-analysis-api)"; MC_EX="$(svc_ip $ING_NS media-catalog-api)/32,$(pod_ips $ING_NS app.kubernetes.io/name=media-catalog-api)"
  KI label pod "$P" si12-blackhole=probe --overwrite >/dev/null
  netpol si12-probe-ts probe "$TS_EX"; sleep 4
  drv_checks d_f34.py ts c12-synth-srt
  KI delete netpol si12-probe-ts >/dev/null; sleep 3
  netpol si12-probe-mc probe "$MC_EX"; sleep 4
  drv_checks d_f34.py mc c12-synth-srt
  KI delete netpol si12-probe-mc >/dev/null; sleep 3
  a=$(snap "$SYN"); echo "  state counters: analysis_failures=$(j "$a" .analysis_failures) probe_meta_failures=$(j "$a" .meta_failures)"
  [[ "$(j "$a" .meta_failures)" -ge 1 ]] && ok "F4: probe_meta_failures counted" || bad "F4: probe_meta_failures not counted"
  [[ "$(j "$a" .analysis_failures)" -ge 1 ]] && ok "F3: analysis_failures counted" || bad "F3: analysis_failures not counted"
  KI label pod "$P" si12-blackhole- >/dev/null; drv d_cmds.py cleanup c12-synth-srt | tail -2
  ;;
f5)   # passphrase Secret: missing, then present with a synthetic canary
  CAN=$(python3 -c "import secrets,string;print(''.join(secrets.choice(string.ascii_letters+string.digits) for _ in range(24)))")
  "$PY" "$CDIR/scratch_pod.py" c12-pass c12-pass "srt://c12-gen-pass.$ING_NS.svc:9000" --secret c12-canary-pass --apply
  sleep 25; ph=$(KI get pod probe-c12-pass -o jsonpath='{.status.phase}/{.status.containerStatuses[0].state.waiting.reason}')
  [[ "$ph" == Pending/ContainerCreating ]] && ok "missing Secret: pod stays ContainerCreating ($ph)" || bad "missing Secret: $ph"
  KI get events --field-selector involvedObject.name=probe-c12-pass -o json | jq -r '.items[].message' | grep -q 'secret "c12-canary-pass" not found' && ok "event names the missing Secret" || bad "event does not name the Secret"
  printf '%s' "$CAN" | KI create secret generic c12-canary-pass --from-file=passphrase=/dev/stdin >/dev/null
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: apps/v1
kind: Deployment
metadata: { name: c12-gen-pass, labels: { app.kubernetes.io/name: c12-gen-pass, streaminsight.io/fixture: cycle12-scratch } }
spec:
  replicas: 1
  selector: { matchLabels: { app.kubernetes.io/name: c12-gen-pass } }
  template:
    metadata: { labels: { app.kubernetes.io/name: c12-gen-pass, streaminsight.io/fixture: cycle12-scratch } }
    spec:
      automountServiceAccountToken: false
      enableServiceLinks: false
      terminationGracePeriodSeconds: 2
      securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
      containers:
        - name: gen
          image: $IMG
          env: [ { name: PASS, valueFrom: { secretKeyRef: { name: c12-canary-pass, key: passphrase } } } ]
          command: ["sh", "-c"]
          args:
            - |
              srt-live-transmit -chunk:1316 "udp://:5000" "srt://:9000?mode=listener&latency=120&passphrase=\$PASS&pbkeylen=16" -s:10000 -loglevel:error &
              sleep 1
              exec ffmpeg -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=1280x720:rate=25 -c:v libx264 -preset ultrafast -tune zerolatency -b:v 2M -muxrate 3M -f mpegts "udp://127.0.0.1:5000?pkt_size=1316"
          securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
          resources: { requests: { cpu: 300m, memory: 128Mi }, limits: { memory: 512Mi } }
---
apiVersion: v1
kind: Service
metadata: { name: c12-gen-pass, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  selector: { app.kubernetes.io/name: c12-gen-pass }
  ports: [ { name: srt, port: 9000, protocol: UDP, targetPort: 9000 } ]
YAML
  KI rollout status deploy/c12-gen-pass --timeout=120s >/dev/null
  KI wait --for=condition=Ready pod/probe-c12-pass --timeout=120s >/dev/null && ok "Secret present: the probe pod starts" || bad "probe pod did not start after the Secret appeared"
  for i in $(seq 1 40); do l=$(drv d_kv.py SOURCE_STATE_SHADOW c12-pass | grep '^KV c12-pass'); [[ "$l" == *" running "* ]] && break; sleep 3; done
  echo "  $l" | cut -c1-120; [[ "$l" == *" running "* ]] && ok "probe connected to the encrypted SRT listener (status running)" || bad "probe did not reach running with the passphrase"
  sleep 20
  n_log=$(KI logs probe-c12-pass | grep -c -- "$CAN"); n_spec=$(KI get pod probe-c12-pass -o yaml | grep -c -- "$CAN"); n_ev=$(KI get events -o yaml | grep -c -- "$CAN")
  n_state=$(drv d_snap.py c12-pass | grep -c -- "$CAN")
  [[ $n_log == 0 ]] && ok "probe logs: 0 canary hits" || bad "canary in probe logs ($n_log)"
  [[ $n_spec == 0 ]] && ok "pod spec/annotations/env: 0 canary hits" || bad "canary in pod spec ($n_spec)"
  [[ $n_ev == 0 ]] && ok "Events (namespace): 0 canary hits" || bad "canary in events ($n_ev)"
  out=$(K -n $ING_NS exec -i si12-drv -- env L_URL=$L_URL python -I /work/d_leak.py "$CAN" 25 2>&1); echo "$out" | sed 's/^/  /' | grep -v "^  PASS\|^  FAIL"; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
  n_argv=$(KI exec probe-c12-pass -- sh -c "cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\\0' ' ' | grep -c -- '$CAN'")
  echo "  INFO (accepted risk F12-5, design risk 3): canary visible in the child tool command lines inside the pod: $n_argv process group(s)"
  KI exec probe-c12-pass -- sh -c "cat /etc/si-probe/passphrase | wc -c; stat -L -c '%a uid=%u gid=%g' /etc/si-probe/passphrase" | tr '\n' ' ' | sed 's/^/  passphrase file (bytes, mode, owner): /'; echo
  "$PY" "$CDIR/scratch_pod.py" c12-pass x --delete; KI delete deploy/c12-gen-pass svc/c12-gen-pass secret/c12-canary-pass --ignore-not-found >/dev/null
  ;;
esac
finish
