#!/usr/bin/env bash
# Sourced by the cycle 5 (media-catalog + Step A) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# L = legacy-core Service, P = media-catalog-api Service (both reached from the in-cluster tools pod; port-forwards truncate bulk transfers),
# G = the gateway (GATEWAY_URL, http://192.0.2.105, also reached from the tools pod via the traefik Service for bulk traffic).
# Optional env: GATEWAY_URL  ING_NS  HELM_RELEASE (media-catalog)  NODE_SSH  KEEP_MEDIA=1
# SAFETY: everything runs against the STAGING cluster. The production monolith (192.0.2.159) is never contacted. Writes only go to the staging
# legacy-core / media-catalog for files named si5-* (and live buffer/record captures taken on staging, tracked in a manifest). 99-cleanup.sh removes them.
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
HELM_RELEASE="${HELM_RELEASE:-media-catalog}"
LSVC=http://legacy-core.$ING_NS.svc.cluster.local
PSVC=http://media-catalog-api.$ING_NS.svc.cluster.local
GSVC=http://traefik.kube-system.svc.cluster.local
UP=/var/lib/streamscope/uploads; CAPS=/var/lib/streamscope/captures
MANIFEST=$CAPS/.si5-manifest
case "$GATEWAY_URL $LSVC $PSVC" in *192.0.2.159*) echo "refusing to run: production address in a target URL" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$ING_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
node() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }
img_of() { KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
cat_pods() { KI get pods -l app.kubernetes.io/name=media-catalog,app.kubernetes.io/component=api --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | sort; }
# kubectl exec streams over the workstation link die now and then; run the long-running work inside pods and retry short reads
kx() { local i out rc; for i in 1 2 3; do out=$(KI exec "$@" 2>/dev/null); rc=$?; (( rc == 0 )) && { printf '%s\n' "$out"; return 0; }; sleep 1; done; return $rc; }
LX() { KI exec deploy/legacy-core -c legacy-core -- "$@"; }
LXI() { KI exec -i deploy/legacy-core -c legacy-core -- "$@"; }  # with stdin       # run in the legacy-core pod (root; creates files like real captures)

# ---- tools pod: the catalog image running sleep (python client, no mounts) ---------------------------------------------------------
TOOLS=ct5-tools
tools_start() {
  KI get pod "$TOOLS" >/dev/null 2>&1 && return 0
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $TOOLS, labels: { app.kubernetes.io/name: ct5-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $(img_of)
      command: ["sleep", "21600"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: tmp, emptyDir: { sizeLimit: 256Mi } } ]
YAML
  KI wait --for=condition=Ready pod/"$TOOLS" --timeout=120s >/dev/null
}
tools_stop() { KI delete pod "$TOOLS" --ignore-not-found --wait=false >/dev/null 2>&1; }
# T <script.py> args... : run a script of this directory in the tools pod (stdin); output on stdout
T() { local s="$1"; shift; cat "$CDIR/lib.py" "$CDIR/$s" | KI exec -i "$TOOLS" -- python - "$@"; }
# Tb <script.py> args... : same, with retries (read-only work)
Tb() { local s="$1" i out rc; shift; for i in 1 2 3; do out=$(T "$s" "$@" 2>&1); rc=$?; (( rc == 0 || rc == 1 )) && { printf '%s\n' "$out"; return $rc; }; sleep 2; done; printf '%s\n' "$out"; return $rc; }
# count PASS/FAIL lines printed by a python script
absorb() { local line; while IFS= read -r line; do case "$line" in PASS:*) ok "${line#PASS: }";; FAIL:*) bad "${line#FAIL: }";; *) echo "  $line";; esac; done; }

# ---- media helpers ---------------------------------------------------------------------------------------------------------------
# mk_ts <path> <packets>: a TS-like file (188-byte packets, 0x47 sync, PID 0x100, incrementing continuity) created from the legacy-core pod
mk_ts() { LX python -c "
import sys
p,n=sys.argv[1],int(sys.argv[2])
with open(p,'wb') as f:
    for i in range(n):
        f.write(bytes([0x47,0x01,0x00,0x10|(i&15)])+bytes([i&255])*184)
" "$1" "$2"; }
track_file() { LX sh -c "echo '$1' >> $MANIFEST"; }
live_pods_ready() { KI get pods -l app.kubernetes.io/name=media-catalog -o jsonpath='{range .items[*]}{.status.containerStatuses[0].ready}{" "}{.status.containerStatuses[0].restartCount}{"\n"}{end}'; }
denials() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\"" | grep -v "comm=\"coredns\"" | grep -vc "signal=urg"' 2>/dev/null; }
helm_chart_args() { echo "$ROOT/deploy/media-catalog"; }
trap 'true' EXIT

# ---- test media (created from the legacy-core pod so the files are owned by 65534 like real captures) ---------------------------------
RUN=t1
media_ensure() {
  if LX sh -c "test -s $CAPS/si5-$RUN-c3.ts && test -L $CAPS/si5-$RUN-out2.ts && test -e $UP/si5-$RUN-u2.ts && test -e '$CAPS/si5-$RUN é ü.ts'" 2>/dev/null; then ok "test media present (si5-$RUN-*)"; return 0; fi
  LXI python - "$CAPS" "$UP" "$RUN" <<'PY' || { bad "cannot create test media"; return 1; }
import os, sys, time
caps, up, run = sys.argv[1:4]
def ts(path, n, mt=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        for i in range(n): f.write(bytes([0x47, 0x01, 0x00, 0x10 | (i & 15)]) + bytes([i & 255]) * 184)
    if mt: os.utime(path, (mt, mt))
now = time.time()
ts(f"{caps}/si5-{run}-c1.ts", 5000, now - 30); ts(f"{caps}/si5-{run}-c2.ts", 800, now - 20); ts(f"{caps}/si5-{run}-c3.ts", 300, now - 10)
open(f"{caps}/si5-{run}-c1.pcap", "wb").write(os.urandom(4096))
ts(f"{caps}/sub/si5-{run}-n.ts", 100, now - 25); ts(f"{caps}/si5-{run}-x.TS", 100, now - 24); ts(f"{caps}/si5-{run} é ü.ts", 100, now - 23)
open(f"{caps}/si5-{run}-notes.txt", "w").write("not media\n")
ts(f"{up}/si5-{run}-u1.ts", 400, now - 40); ts(f"{up}/si5-{run}-u2.ts", 400, now - 35)
open(f"/var/lib/streamscope/pq/si5-{run}-secret.txt", "w").write("secret\n")
for link, tgt in ((f"{caps}/si5-{run}-link.ts", f"{caps}/si5-{run}-c1.ts"), (f"{caps}/si5-{run}-out.ts", "/var/lib/streamscope/config/config.json"), (f"{caps}/si5-{run}-out2.ts", f"/var/lib/streamscope/pq/si5-{run}-secret.txt")):
    if os.path.lexists(link): os.unlink(link)
    os.symlink(tgt, link)
PY
  ok "test media created (3 captures + pcap sibling, nested, symlinks, upper-case, unicode name, notes.txt, 2 uploads)"
}

# ---- scratch catalog pods (own DB schema `catscratch`, the same si-media mount; never the shared Deployment) --------------------------------
# scr_pod <name> '<json object of env overrides>' : a pod built from the live Deployment's pod spec with the overrides, labelled ct5-scratch.
# The importer is off unless the overrides turn it on (it must not write the shared tables: the scratch schema is separate anyway).
SCR_SCHEMA=catscratch
scr_pod() {
  local name="$1" ov="${2:-{\}}"
  KI delete pod "$name" --ignore-not-found --wait=true >/dev/null 2>&1
  KI get deploy media-catalog-api -o json | jq --arg n "$name" --arg sch "$SCR_SCHEMA" --argjson ov "$ov" '
    .spec.template.spec as $s
    | {apiVersion:"v1", kind:"Pod", metadata:{name:$n, labels:{"app.kubernetes.io/name":"ct5-scratch"}},
       spec:($s | .terminationGracePeriodSeconds=20 | .automountServiceAccountToken=false | .enableServiceLinks=false
         | .containers[0].lifecycle=null | .containers[0].resources={requests:{cpu:"50m",memory:"128Mi"},limits:{memory:"1Gi"}}
         | .containers[0].env = ((.containers[0].env | map(. as $e | select(($e.name != "CAT_DB_SCHEMA") and (($ov | has($e.name)) | not)))) + [{name:"CAT_DB_SCHEMA",value:$sch}] + ($ov | to_entries | map({name:.key,value:.value}))))}' \
    | KI apply -f - >/dev/null || return 1
  local i; for ((i=0; i<90; i++)); do [[ "$(KI get pod "$name" -o jsonpath='{.status.phase}' 2>/dev/null)" == Running ]] && break; sleep 1; done
  # the app needs the schema before it serves requests: migrate inside the pod (idempotent), the app retries the DB itself
  KI exec "$name" -c media-catalog-api -- python -m media_catalog migrate >/dev/null 2>&1 || true
  for ((i=0; i<30; i++)); do [[ -n "$(scr_ip "$name")" ]] && break; sleep 1; done
}
scr_ip() { KI get pod "$1" -o jsonpath='{.status.podIP}' 2>/dev/null; }
scr_url() { echo "http://$(scr_ip "$1"):8080"; }
scr_cleanup() { KI get pods -l app.kubernetes.io/name=ct5-scratch -o name 2>/dev/null | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1; true; }

# ---- resource sampling from inside the pods (cgroup v2), copied from cycle 6 ----
pod_sampler() {
  local out="$1" sel="$2" iv="${3:-2}"
  ( while :; do
      for p in $(KI get pods -l "$sel" --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null); do
        ( r=$(KI exec "$p" -- sh -c 'echo $(cat /sys/fs/cgroup/memory.current) $(cat /sys/fs/cgroup/memory.peak) $(grep usage_usec /sys/fs/cgroup/cpu.stat | cut -d" " -f2)' 2>/dev/null); [[ -n "$r" ]] && echo "$(date +%s.%N | cut -c1-14) $p $r" >> "$out" ) &
      done
      sleep "$iv"
    done ) >/dev/null 2>&1 &
  echo $!; disown $! 2>/dev/null
}
# sample_peaks <file> : per pod: peak memory (MiB, memory.peak), peak and mean CPU (cores, from usage_usec deltas); one summary line per pod, then "ALL maxmem maxcpu"
sample_peaks() {
  python3 - "$1" <<'PY'
import collections, sys
rows = collections.defaultdict(list)
try:
    lines = open(sys.argv[1]).readlines()
except OSError:
    lines = []
for line in lines:
    f = line.split()
    if len(f) == 5:
        rows[f[1]].append((float(f[0]), int(f[2]), int(f[3]), int(f[4])))
mm = mc = 0
for pod, r in sorted(rows.items()):
    r.sort()
    peak = max(x[2] for x in r) / 1048576
    rates = [(b[3] - a[3]) / 1e6 / (b[0] - a[0]) for a, b in zip(r, r[1:]) if b[0] - a[0] > 0.5]
    pc = max(rates) if rates else 0.0
    mean = (r[-1][3] - r[0][3]) / 1e6 / (r[-1][0] - r[0][0]) if len(r) > 1 and r[-1][0] > r[0][0] else 0.0
    mm, mc = max(mm, peak), max(mc, pc)
    print(f"  {pod}: {len(r)} samples, memory peak {peak:.0f} MiB, cpu peak {pc:.2f} cores, mean {mean:.2f} cores")
print(f"ALL {mm:.0f} {mc:.2f}")
PY
}


SEL_CAT='app.kubernetes.io/name=media-catalog,app.kubernetes.io/component=api'
# rx_tx : bytes received/sent on the NFS NIC of the node
nic_bytes() { node "awk '/enp1s0f0/ {gsub(\":\",\" \"); print \$2, \$10}' /proc/net/dev"; }
root_free_mb() { node "df -m --output=avail / | tail -1" | tr -d ' '; }
# record_rec <seconds> : start a record on hallmark through legacy-core (L from the workstation via exec), prints the path
rec_status() { LX python -c "
import urllib.request,json,sys
s=json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/status'))
x=[v for v in s['streams'] if v['id']=='hallmark'][0]; m=x['metrics']
print(json.dumps({'status':x['status'],'error':x['error'],'rtp_loss':m['rtp_loss'],'cc':m['cc_errors'],'sync':m['sync_errors'],'rec':x.get('recording'),'last':x.get('last_recording')}))"; }

# cat_sql <SQL with %s> [params] : tab-separated rows from the catalog database (credentials stay in the pod)
cat_sql() {
  local args="null"; [[ $# -gt 1 ]] && args=$(printf '%s\n' "${@:2}" | jq -R . | jq -sc .)
  KI exec -i deploy/media-catalog-api -c media-catalog-api -- env "SQL=$1" "ARGS=$args" python -c "
import json, os, psycopg
with psycopg.connect(os.environ['CAT_DB_URL'], autocommit=True) as c:
    cur = c.execute(os.environ['SQL'], json.loads(os.environ['ARGS']))
    if cur.description:
        for row in cur.fetchall(): print('\t'.join(str(v) for v in row))
" 2>/dev/null
}

# cat_sampler <outfile> [interval] : lines "epoch pod anon_bytes dirty_bytes cache_bytes cpu_usec" for every Running catalog pod (anon = the RSS that matters;
# memory.peak also counts clean page cache, which fills up to the limit while a file is read back and is reclaimable)
cat_sampler() {
  local out="$1" iv="${2:-2}"
  ( while :; do
      for p in $(KI get pods -l "$SEL_CAT" --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null); do
        ( r=$(KI exec "$p" -c media-catalog-api -- sh -c 'echo $(grep -E "^(anon|file_dirty|file) " /sys/fs/cgroup/memory.stat | cut -d" " -f2 | tr "\n" " ") $(grep usage_usec /sys/fs/cgroup/cpu.stat | cut -d" " -f2)' 2>/dev/null); [[ -n "$r" ]] && echo "$(perl -MTime::HiRes=time -e 'printf "%.3f", time') $p $r" >> "$out" ) &
      done
      sleep "$iv"
    done ) >/dev/null 2>&1 &
  echo $!; disown $! 2>/dev/null
}
# cat_peaks <file> : per pod peak anon / dirty (MiB) and peak and mean CPU (cores); last line "ALL max_anon max_dirty max_cpu"
cat_peaks() {
  python3 - "$1" <<'PY'
import collections, sys
rows = collections.defaultdict(list)
for line in open(sys.argv[1]).read().splitlines():
    f = line.split()
    if len(f) == 6: rows[f[1]].append((float(f[0]), int(f[2]), int(f[4]), int(f[3]), int(f[5])))  # memory.stat order: anon file file_dirty; tuple: anon dirty file cpu
ma = md = mc = 0
for pod, r in sorted(rows.items()):
    r.sort(); a = max(x[1] for x in r) / 1048576; d = max(x[2] for x in r) / 1048576
    rates = [(b[4] - x[4]) / 1e6 / (b[0] - x[0]) for x, b in zip(r, r[1:]) if b[0] - x[0] > 0.5]
    pc = max(rates) if rates else 0.0
    mean = (r[-1][4] - r[0][4]) / 1e6 / (r[-1][0] - r[0][0]) if len(r) > 1 and r[-1][0] > r[0][0] else 0.0
    ma, md, mc = max(ma, a), max(md, d), max(mc, pc)
    print(f"  {pod}: {len(r)} samples, anon (RSS) peak {a:.0f} MiB, dirty page cache peak {d:.0f} MiB, cpu peak {pc:.2f} cores, mean {mean:.2f}")
print(f"ALL {ma:.0f} {md:.0f} {mc:.2f}")
PY
}
