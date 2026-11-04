#!/usr/bin/env bash
# HPA / PDB / resources / security: spec checks, PDB eviction behaviour, HPA scale-up under bounded load and scale-down afterwards (staging only),
# resource peaks from the sampler, OOM/restart/AppArmor checks (G14). LOAD_S (default 240) bounds each load; DOWN_S (default 600) bounds the wait for scale-down.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
LOAD_S="${LOAD_S:-240}"; DOWN_S="${DOWN_S:-600}"
# ---- specs
for h in source-registry-api:2:4:150 probe-gateway:2:6:100; do IFS=: read -r n lo hi cpu <<<"$h"
  j=$(KS get hpa "$n" -o json)
  check "HPA $n: min $lo, max $hi, CPU target ${cpu}%" test "$(echo "$j" | jq -r '[.spec.minReplicas,.spec.maxReplicas,.spec.metrics[0].resource.target.averageUtilization]|join(":")')" = "$lo:$hi:$cpu"
  check "PDB $n: minAvailable 1" test "$(KS get pdb "$n" -o jsonpath='{.spec.minAvailable}')" = 1
done
check "source-registry-api resources: requests 100m/256Mi, memory limit 768Mi" test "$(KS get deploy source-registry-api -o json | jq -r '.spec.template.spec.containers[0].resources|[.requests.cpu,.requests.memory,.limits.memory]|join(":")')" = "100m:256Mi:768Mi"
check "probe-gateway resources: requests 100m/128Mi, memory limit 512Mi" test "$(KS get deploy probe-gateway -o json | jq -r '.spec.template.spec.containers[0].resources|[.requests.cpu,.requests.memory,.limits.memory]|join(":")')" = "100m:128Mi:512Mi"
check "follower resources: requests 20m/96Mi, limit 256Mi; Recreate; PVC readOnly; uid 0; drop ALL" test "$(KI get deploy source-registry-follower -o json | jq -r '[.spec.template.spec.containers[0].resources.requests.cpu,.spec.template.spec.containers[0].resources.requests.memory,.spec.template.spec.containers[0].resources.limits.memory,.spec.strategy.type,(.spec.template.spec.volumes[]|select(.persistentVolumeClaim)|.persistentVolumeClaim.readOnly),.spec.template.spec.securityContext.runAsUser,(.spec.template.spec.containers[0].securityContext.capabilities.drop|join(","))]|join(":")')" = "20m:96Mi:256Mi:Recreate:true:0:ALL"
check "pods run non-root (API/gateway uid 10001), read-only rootfs, drop ALL" test "$(KS get pods -l 'app.kubernetes.io/name in (source-registry,probe-gateway)' -o json | jq '[.items[]|.spec.containers[0].securityContext|(.readOnlyRootFilesystem==true and .allowPrivilegeEscalation==false and (.capabilities.drop|index("ALL")!=null))]|all')" = true -a "$(KS get pods -l app.kubernetes.io/name=probe-gateway -o jsonpath='{.items[0].spec.securityContext.runAsUser}')" = 10001
# ---- PDB: evict one pod (allowed), then the other at once (refused)
evict() { printf '{"apiVersion":"policy/v1","kind":"Eviction","metadata":{"name":"%s","namespace":"%s"}}' "$2" "$1" | K create --raw "/api/v1/namespaces/$1/pods/$2/eviction" -f - 2>&1; }
for app in source-registry:component=api probe-gateway:; do n=${app%%:*}; sel="app.kubernetes.io/name=$n"; [[ "$app" == source-registry:* ]] && sel="$sel,app.kubernetes.io/component=api"
  pods=($(KS get pods -l "$sel" -o name | sed 's|pod/||'))
  o1=$(evict "$STG_NS" "${pods[0]}"); o2=$(evict "$STG_NS" "${pods[1]}")
  if echo "$o1" | grep -q '"status": "Success"\|Success'; then ok "PDB $n: first eviction allowed"; else bad "PDB $n first eviction: $o1"; fi
  if echo "$o2" | grep -qi 'disruption budget\|Too Many'; then ok "PDB $n: second eviction refused while the first pod is not ready (minAvailable 1)"; else bad "PDB $n second eviction not refused: $o2"; fi
  KS rollout status deploy/$n --timeout=240s >/dev/null 2>&1; sleep 5
done
check "pods ready again (2/2 each)" test "$(KS get deploy source-registry-api -o jsonpath='{.status.readyReplicas}')" = 2 -a "$(KS get deploy probe-gateway -o jsonpath='{.status.readyReplicas}')" = 2
# ---- HPA scale-up under bounded load
top_start
one() { # one <deploy> <hpa> <target> <threads> <rps> <label>
  local d="$1" tgt="$3" th="$4" rps="$5" lbl="$6" i mx=0 cur
  info "$lbl: ${LOAD_S}s of $rps rps ($th threads) ..."
  bg_start "hpa-$lbl" d_hpaload.py "$LOAD_S" "$tgt" "$th" "$rps" "hpa-$lbl"
  for ((i=0;i<LOAD_S+20;i+=10)); do cur=$(KS get deploy "$d" -o jsonpath='{.status.replicas}'); [[ ${cur:-0} -gt $mx ]] && mx=$cur; sleep 10; done
  bg_wait "hpa-$lbl" 60 || bad "$lbl load did not finish"
  res=$(KS exec si11-drv -- cat /work/hpa-$lbl.json); info "$lbl load result: $res; HPA: $(KS get hpa "$2" --no-headers | tr -s ' ')"
  check "$lbl: HPA scaled up (max replicas seen $mx > 2)" test "$mx" -gt 2
  check "$lbl: load had 0 non-2xx" test "$(echo "$res" | jq .non2xx)" = 0
}
if [[ -z "${SKIP_HPA:-}" ]]; then
one source-registry-api source-registry-api reg 8 200 reg
one probe-gateway probe-gateway gw 6 300 gw
# ---- scale-down (HPA default stabilization window is 5 minutes)
info "waiting up to ${DOWN_S}s for both back to 2 replicas"
t0=$(date +%s); while :; do a=$(KS get deploy source-registry-api -o jsonpath='{.status.replicas}'); b=$(KS get deploy probe-gateway -o jsonpath='{.status.replicas}'); [[ $a -le 2 && $b -le 2 ]] && break; (( $(date +%s)-t0 > DOWN_S )) && break; sleep 15; done
dt=$(( $(date +%s)-t0 )); check "scaled back down to 2/2 after $dt s (api $a, gateway $b)" test "$a" -le 2 -a "$b" -le 2
fi
top_stop
info "peaks (kubectl top, 10 s samples over this script): source-registry-api $(top_peak 'source-registry-api'), probe-gateway $(top_peak 'probe-gateway'), follower $(top_peak 'source-registry-follower'), legacy-core $(top_peak 'legacy-core')"
# ---- restarts, OOM, AppArmor
r=$(K get pods -A -o json | jq -r '[.items[]|select(.metadata.name|test("source-registry|probe-gateway"))|.status.containerStatuses[]?|select(.lastState.terminated.reason=="OOMKilled")]|length')
check "no OOM kills of cycle 11 pods" test "$r" = 0
info "restart counts: $(K get pods -A -o json | jq -r '[.items[]|select(.metadata.name|test("source-registry|probe-gateway"))|.status.containerStatuses[]?.restartCount]|add')"
aa_all=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "sudo -n dmesg -T 2>/dev/null | grep -c 'apparmor=\"DENIED\"'; true" 2>/dev/null)
aa_py=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "sudo -n dmesg -T 2>/dev/null | grep 'apparmor=\"DENIED\"' | grep 'comm=\"python\"' | grep -vc 'operation=\"ptrace\"'; true" 2>/dev/null)
aa_pt=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "sudo -n dmesg -T 2>/dev/null | grep 'apparmor=\"DENIED\"' | grep 'comm=\"python\"' | grep -c 'operation=\"ptrace\"'; true" 2>/dev/null)
info "node kernel log (since boot): apparmor DENIED total $aa_all; comm=python non-ptrace $aa_py; comm=python ptrace(read) of an unconfined peer $aa_pt (legacy-core's recorder helpers at the time of the real-input captures; the new pods never ptrace)"
if [[ -z "$aa_py" ]]; then info "(dmesg not readable over ssh: AppArmor check not run)"; else check "no apparmor DENIED (file/net/signal) from python containers: the new pods run the default containerd profile and write only /tmp" test "$aa_py" = 0; fi
finish
