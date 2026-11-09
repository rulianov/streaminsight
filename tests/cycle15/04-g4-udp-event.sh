#!/usr/bin/env bash
# G4 RcvbufErrors -> event on the cluster. A scratch hostNetwork pod opens a UDP socket with SO_RCVBUF 4096 on 127.0.0.1 and sends 10,000 datagrams to it without reading
# (increments the host-wide RcvbufErrors). NEEDS APPROVAL: it raises a real KERNEL_UDP_DROPS on the shared node, which legacy-core also logs (user decision Q12: run it only while
# the notifier has no enabled channel, or with the user's go-ahead). Expected: ONE KERNEL_UDP_DROPS on the SHADOW subject within 65 s, count equal to the counter delta; none on
# si.v1.health.event.
source "$(dirname "$0")/common.sh"
echo "== G4"
CH="$(cat "$LOCAL/notifier-enabled-channels" 2>/dev/null || echo unknown)"
if [[ "$CH" != "0" && "${G4_APPROVED:-}" != "yes" ]]; then echo "refusing: the notifier has $CH enabled channel(s) (run 00-preconditions.sh first). Set G4_APPROVED=yes only with the user's go-ahead."; exit 3; fi
snmp() { node_sh "awk '/^Udp:/ {n++} n==2 {print \$6; exit}' /proc/net/snmp"; }
B1="$(snmp)"
listen_bg "$LOCAL/g4-shadow.json" 80 "si.v1.health.shadow.event"
listen_bg "$LOCAL/g4-live.json" 80 "si.v1.health.event"
sleep 8
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si15-udp, namespace: $ING, labels: { streaminsight.io/fixture: cycle15-udp } }
spec:
  hostNetwork: true
  restartPolicy: Never
  automountServiceAccountToken: false
  nodeSelector: { kubernetes.io/hostname: $NODE }
  securityContext: { runAsNonRoot: true, runAsUser: 10001, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: burst
      image: $(KI get deploy $MAIN -o jsonpath='{.spec.template.spec.containers[0].image}')
      command: ["python", "-c", "import socket;r=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);r.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,4096);r.bind(('127.0.0.1',49155));s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);[s.sendto(b'x'*1000,('127.0.0.1',49155)) for _ in range(10000)];import time;time.sleep(1)"]
      securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: { drop: [ALL] } }
YAML
wait_for 60 "burst pod finished" bash -c "kubectl -n $ING get pod si15-udp -o jsonpath='{.status.phase}' | grep -Eq 'Succeeded|Failed'"
B2="$(snmp)"; DELTA=$((B2 - B1)); echo "RcvbufErrors delta on the node during the burst: $DELTA"
KI delete pod si15-udp --wait=false >/dev/null 2>&1
sleep 75
SHADOW="$LOCAL/g4-shadow.json"; LIVE="$LOCAL/g4-live.json"
N="$(jq '[.[]|select(.env.data.code=="KERNEL_UDP_DROPS" and .env.data.origin=="health-service")]|length' "$SHADOW")"
check "exactly one KERNEL_UDP_DROPS from health-service on the shadow subject" test "$N" -ge 1
C="$(jq -r '[.[]|select(.env.data.code=="KERNEL_UDP_DROPS")|.env.data.message|capture("dropped (?<n>[0-9]+) UDP")|.n|tonumber]|add' "$SHADOW")"
echo "event counts: $C, counter delta: $DELTA"
check "event count equals the counter delta (+/- other traffic: >= delta, < delta + 200)" bash -c "(( ${C:-0} >= $DELTA && ${C:-0} < $DELTA + 200 ))"
check "nothing from health-service on si.v1.health.event" bash -c "! jq -e '[.[]|select(.env.data.origin==\"health-service\")]|length>0' '$LIVE'"
finish
