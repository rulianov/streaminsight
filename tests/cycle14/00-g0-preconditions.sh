#!/usr/bin/env bash
# G0 preconditions (read-only, needs no approval; also the S0 30 min baseline when run with C14_BASELINE_MIN=30). Computes H and writes .local/g0.json.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
echo "== G0: node, pods, H, real sources, daemon sets, NATS, PG, disk, images, no other cycle running"
check "node $NODE Ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' get node '$NODE' -o json | jq -e '.status.conditions[]|select(.type==\"Ready\")|.status==\"True\"'"
PODS="$(K get pods -A --field-selector "spec.nodeName=$NODE" -o json | jq '[.items[]|select(.status.phase!="Succeeded" and .status.phase!="Failed")]|length')"
H=$((221 - PODS - 6)); [ "$H" -lt 0 ] && H=0
echo "  non-terminal pods on $NODE: $PODS   H = 221 - $PODS - 6 = $H"
if [ "$H" -ge 50 ]; then ok "H = $H >= 50"; else bad "H = $H < 50: STOP and ask (the density criteria would be mostly extrapolated)"; fi
REAL_CRS="$(K -n streaminsight-ingest get livesources -o json | jq '.items|length')"
REAL_RUN="$(K -n streaminsight-ingest get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[]|select(.status.phase=="Running")]|length')"
[ "$REAL_CRS" = "13" ] && ok "13 real CRs" || bad "real CRs: $REAL_CRS (expected 13)"
[ "$REAL_RUN" = "13" ] && ok "13 real probes Running" || echo "NOTE: real probes Running: $REAL_RUN; waived by the user (2026-11-11): the real sources stay on the legacy engine, the guard still watches their state"
LEG="$(K get --raw "/api/v1/namespaces/streaminsight-ingest/services/legacy-core:80/proxy/api/status" 2>/dev/null | jq '.streams|length' 2>/dev/null || echo 0)"
[ "${LEG:-0}" -ge 13 ] && ok "legacy-core reports $LEG streams (>= 13)" || bad "legacy-core streams: ${LEG:-0}"
FAKE_LABELS='{"kubernetes.io/os":"kwok-fake","kubernetes.io/arch":"amd64","type":"kwok"}'      # the labels deploy/si-loadgen/kwok/node.yaml.tpl gives a fake node
KW="$(K get ds -A -o json | jq --argjson fl "$FAKE_LABELS" '[.items[]|select(.spec.template.spec.tolerations//[]|any(.key=="kwok.x-k8s.io/node" or .operator=="Exists" and (.key==null or .key=="")))|select((.spec.template.spec.nodeSelector//{})|to_entries|all(.value==$fl[.key]))]|length')"
[ "$KW" = "0" ] && ok "no DaemonSet would place a pod on a fake node (they tolerate the taint but select os=linux; fake nodes are labelled kwok-fake): C2-C4 possible" || echo "NOTE: $KW DaemonSet(s) tolerate everything: C2-C4 are SKIPPED, not failed"
NATS_RES="$(K get --raw "/api/v1/namespaces/streaminsight-data/services/nats-headless:8222/proxy/jsz" 2>/dev/null | jq '(.reserved_storage//.reserved_store//0)/1048576|floor' 2>/dev/null || echo 99999)"
[ "$NATS_RES" -le 2992 ] && ok "shared NATS reserved $NATS_RES MiB <= 2,992" || bad "shared NATS reserved $NATS_RES MiB"
PGPRIMARY="$(pg_primary)"; [ -n "$PGPRIMARY" ] && ok "CNPG primary is $PGPRIMARY" || bad "no CNPG primary found (label cnpg.io/instanceRole=primary)"
PGB="$(K -n "$PGNS" get --raw "/api/v1/namespaces/$PGNS/pods/${PGPRIMARY:-none}:9187/proxy/metrics" 2>/dev/null | awk '/^cnpg_backends_total/ {s += $NF} END {print s+0}')"
[ "$PGB" -le 45 ] && ok "PostgreSQL backends $PGB <= 45" || bad "PostgreSQL backends $PGB"
FREE="$(node_sh "df -BG --output=avail / | tail -1 | tr -dc 0-9" 2>/dev/null || echo 0)"
[ "${FREE:-0}" -ge 40 ] && ok "root-fs free ${FREE} GB >= 40" || bad "root-fs free ${FREE:-?} GB"
UDPL="$(node_sh "ss -uanH 2>/dev/null | awk '{n=split(\$4,a,\":\"); p=a[n]+0; if (p>=5000 && p<=5300) c++} END {print c+0}'" 2>/dev/null || echo 99)"
[ "${UDPL:-99}" = 0 ] && ok "no UDP socket on the node uses the bench-reserved ports 5000-5300" || bad "UDP sockets on 5000-5300: ${UDPL:-?} (the nodeprobe excludes drops on these ports as the bench's own: they must be free; or change nodeprobe.benchUdpPorts)"
OTHER="$(K get ns -o name | grep -c 'si-c1[0-9]*-scratch\|si9s\|si-c9')"
[ "$OTHER" = "0" ] && ok "no other cycle's cluster test running" || echo "NOTE: other cycle scratch namespaces exist ($OTHER): waived by the user (2026-11-11), kept in place; their pods count in H"
if [ -n "$ECR_REGISTRY" ]; then
  for r in si-loadgen source-controller probe-worker alarm-service metrics-service; do check "ECR repo streaminsight/$r reachable" aws ecr describe-images --repository-name "streaminsight/$r" --region us-east-1 --max-items 1; done
else echo "NOTE: C14_ECR_REGISTRY unset: image presence not checked"; fi
CPU_REQ="$(K get pods -A --field-selector "spec.nodeName=$NODE" -o json | jq '[.items[]|select(.status.phase!="Succeeded" and .status.phase!="Failed" and (.metadata.labels["streaminsight.io/bench"]//"")!="c14")|.spec.containers[].resources.requests.cpu//"0"|if endswith("m") then (.[:-1]|tonumber) else (tonumber*1000) end]|add|floor')"
# requests of the pods the scheduler counts: terminal pods (completed Jobs keep their spec) and bench pods are excluded; the first cluster run overstated this by ~35 GiB and 17 cores
MEM_REQ="$(K get pods -A --field-selector "spec.nodeName=$NODE" -o json | jq '[.items[]|select(.status.phase!="Succeeded" and .status.phase!="Failed" and (.metadata.labels["streaminsight.io/bench"]//"")!="c14")|.spec.containers[].resources.requests.memory//"0"|(if endswith("Gi") then (.[:-2]|tonumber*1073741824) elif endswith("Mi") then (.[:-2]|tonumber*1048576) elif endswith("Ki") then (.[:-2]|tonumber*1024) elif endswith("G") then (.[:-1]|tonumber*1000000000) elif endswith("M") then (.[:-1]|tonumber*1000000) elif endswith("k") then (.[:-1]|tonumber*1000) else tonumber end)]|add|floor')"
ALLOC_CPU="$(K get node "$NODE" -o json | jq '.status.allocatable.cpu|tonumber*1000|floor')"; ALLOC_MEM="$(K get node "$NODE" -o json | jq '.status.allocatable.memory|(if endswith("Ki") then (.[:-2]|tonumber*1024) else tonumber end)|floor')"
NB="$(K get pods -A -o json | jq -c '[.items[]|select((.metadata.labels["streaminsight.io/bench"]//"")!="c14")] | {restarts:([.[].status.containerStatuses[]?.restartCount]|add//0), ooms:([.[].status.containerStatuses[]?|select(.lastState.terminated.reason=="OOMKilled")]|length), evicted:([.[]|select(.status.reason=="Evicted")]|length)}' 2>/dev/null)"
NATS_STORE="$(K get --raw "/api/v1/namespaces/streaminsight-data/services/nats-headless:8222/proxy/jsz" 2>/dev/null | jq '.storage//.store//0' 2>/dev/null || echo 0)"
MEMAV="$(node_sh "awk '/MemAvailable/ {printf \"%.2f\", \$2/1048576}' /proc/meminfo" 2>/dev/null)"
jq -n --argjson fg "${FREE:-0}" --argjson ma "${MEMAV:-0}" --argjson nb "${NB:-null}" --argjson nstore "${NATS_STORE:-0}" --argjson pods "$PODS" --argjson h "$H" --argjson pg "$PGB" --argjson cpu "${CPU_REQ:-0}" --argjson mem "${MEM_REQ:-0}" --argjson acpu "${ALLOC_CPU:-0}" --argjson amem "${ALLOC_MEM:-0}" --argjson nats "${NATS_RES:-0}" \
  '{nonbench:$nb, shared_nats_store_bytes:$nstore, pods_at_g0:$pods, H:$h, pg_backends:$pg, nonbench_cpu_m:$cpu, nonbench_mem:$mem, allocatable_cpu_m:$acpu, allocatable_mem:$amem, shared_nats_reserved_mib:$nats, rootfs_free_gb:$fg, mem_available_gib:$ma, at:(now|floor)}' > "$LOCAL/g0.json"
echo "baseline written: $LOCAL/g0.json (the 30 min mean/p99 of every guard measure is recorded by the in-cluster collector during S0)"
finish
