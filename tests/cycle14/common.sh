#!/usr/bin/env bash
# Sourced by the cycle 14 (scale benchmark) cluster gates. WRITTEN, NOT RUN by the coder: nothing here may be applied to a cluster without the user's approval of the packets
# A1..A7 (docs/design/cycle14-scale-benchmark.md 2.3). Every script that changes anything calls `approve <ID> "<what>"` first; without `C14_APPROVED_<ID>=yes` in the environment it exits 3
# BEFORE any kubectl/helm/ssh call. Read-only scripts (00-g0-preconditions.sh, 99-cleanup.sh without --execute) need no approval.
# bash 3.2 / BSD userland compatible (macOS workstation). The kubeconfig is only ever passed by path (--kubeconfig), never read, printed or copied. No loop runs on the workstation:
# measurement and safety loops are in-cluster (si-loadgen guard / driver / reaper); the workstation starts them and reads results.
# Every object the bench creates carries streaminsight.io/bench=c14 and lives in si-c14-bench / si-c14-cp (except the named cluster-scoped objects of A1/A2/A4).
set -uo pipefail
NSB="${C14_NS_BENCH:-si-c14-bench}"; NSC="${C14_NS_CP:-si-c14-cp}"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; ROOT="$(cd "$CDIR/../.." && pwd)"
LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"
KUBECONFIG_PATH="${C14_KUBECONFIG:-$HOME/.kube/k3s.yaml}"
for _ns in "$NSB" "$NSC"; do case "$_ns" in si-c14-*) ;; *) echo "refusing to run: namespace '$_ns' is not a si-c14-* bench namespace (C14_NS_BENCH / C14_NS_CP)" >&2; exit 2;; esac; done
NODE="${C14_NODE:-tsanalyzer}"; NODE_SSH="${C14_NODE_SSH:-rulianov@192.0.2.105}"
ECR_REGISTRY="${C14_ECR_REGISTRY:-}"      # <account-id>.dkr.ecr.us-east-1.amazonaws.com (set by the tester; never a credential)
RELEASE="${C14_RELEASE:-si-c14}"
case "${GATEWAY_URL:-}${LEGACY_URL:-}${C14_URL:-}" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
K() { kubectl --kubeconfig="$KUBECONFIG_PATH" "$@"; }
KB() { K -n "$NSB" "$@"; }
KCP() { K -n "$NSC" "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
finish() { echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
wait_for() {      # wait_for <seconds> <description> <command...>: poll every 2 s (a bounded wait, not a measurement loop)
  local t="$1" d="$2" i; shift 2
  for ((i=0; i<t; i+=2)); do "$@" >/dev/null 2>&1 && return 0; sleep 2; done
  echo "  (timeout waiting for: $d)"; return 1
}
# approve <A1..A7> <what>: exits 3 unless the environment carries the user's explicit approval for that packet
approve() {
  local id="$1" var; var="C14_APPROVED_$1"
  if [ "${!var:-}" != "yes" ]; then
    echo "REFUSED: $(basename "$0") needs approval $id ($2). Set $var=yes ONLY after the user approved packet $id in docs/design/cycle14-scale-benchmark.md 2.3." >&2
    exit 3
  fi
}
# approve_all <ID>...: every listed approval must be present
approve_all() { local a; for a in "$@"; do approve "$a" "required together: $*"; done; }
images() {        # images <tag-loadgen> <tag-sc> <tag-probe-bench> -> helm --set flags (the tags come from the Kaniko builds)
  [ -n "$ECR_REGISTRY" ] || { echo "set C14_ECR_REGISTRY (account id registry host)" >&2; exit 2; }
  echo "--set images.loadgen=$ECR_REGISTRY/streaminsight/si-loadgen:$1 --set images.sourceController=$ECR_REGISTRY/streaminsight/source-controller:$2 --set images.probe=$ECR_REGISTRY/streaminsight/probe-worker:$3"
}
g0() { jq -r "$1" "$LOCAL/g0.json"; }     # one value of the G0 baseline written by 00-g0-preconditions.sh
node_sh() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }       # READ-ONLY commands on the node (cat /proc/..., df); the only writes are in 03-node-prep.sh (A2) and 99-cleanup.sh --level 3
gate() {          # gate <G2..G13> <figures.json>: evaluates with gates.py, counts PASS:/FAIL:
  local out rc; out="$(python3 "$CDIR/gates.py" "$1" "$2" 2>&1)"; rc=$?
  echo "$out"; PASS=$((PASS + $(grep -c '^PASS:' <<<"$out"))); FAIL=$((FAIL + $(grep -c '^FAIL:' <<<"$out"))); return $rc
}
fetch_results() { KB exec deploy/c14-collector -- cat /results/c14.jsonl > "$LOCAL/c14.jsonl" 2>/dev/null; }
guard_state() { KB get cm c14-guard -o jsonpath='{.data.state}' 2>/dev/null; }
run_stage() {     # run_stage <STAGE>: starts the in-cluster driver Job and returns; progress = guard_state / kubectl logs job/c14-driver-<stage>
  local st="$1" lc; lc="$(echo "$st" | tr 'A-Z,' 'a-z-')"
  KB delete jobs -l streaminsight.io/bench=c14 --field-selector "metadata.name=c14-driver-$lc" --ignore-not-found --wait=true >/dev/null 2>&1       # a Job template is immutable: a re-run of a stage starts from a fresh Job (our own, labelled; kubectl refuses NAME together with -l, hence the field selector)
  # shellcheck disable=SC2046
  helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts --install "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set-string "driver.stage=${st//,/\\,}" >/dev/null || return 1
  echo "driver job c14-driver-$lc started (in-cluster); follow: kubectl -n $NSB logs -f job/c14-driver-$lc"
}
wait_stage() {    # wait_stage <STAGE> <seconds>: waits for the driver Job to finish (bounded)
  local lc; lc="$(echo "$1" | tr 'A-Z,' 'a-z-')"
  wait_for "$2" "driver job c14-driver-$lc to finish" bash -c "KUBECONFIG_PATH='$KUBECONFIG_PATH'; kubectl --kubeconfig=\"\$KUBECONFIG_PATH\" -n $NSB get job c14-driver-$lc -o json | jq -e '.status.succeeded==1 or .status.failed==1' >/dev/null"
}

need_yaml() { python3 -c 'import yaml' 2>/dev/null || { echo "PyYAML is required on the workstation (python3 -m pip install pyyaml)" >&2; exit 2; }; }
ensure_fake_nodes() {   # ensure_fake_nodes <n>: kwok fake nodes c14-kwok-0..n-1 (A4; 1,100 pods each), idempotent; the tpl is vendored in deploy/si-loadgen/kwok/
  local n="$1" i tpl="$ROOT/deploy/si-loadgen/kwok/node.yaml.tpl"
  [ -f "$tpl" ] || { echo "missing $tpl" >&2; return 1; }
  for ((i=0; i<n; i++)); do KWOK_NODE="c14-kwok-$i" envsubst '${KWOK_NODE}' < "$tpl" | K apply -f - >/dev/null || return 1; done
}
prep_cp() {             # prep_cp <fake-nodes> <kvsim-shards>: the bench operator works in si-c14-cp, one kvsim pod per 1,000 simulated sources
  ensure_fake_nodes "$1" || return 1
  helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set operator.targetNamespace="$NSC" --set kvsim.shards="$2" --set operator.replicas=1 >/dev/null
}
prep_bench() {          # the bench operator back on the real node's namespace (stages P D S R C1), no kvsim
  helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set operator.targetNamespace="$NSB" --set kvsim.shards=0 --set operator.replicas=1 >/dev/null
}
scratch_release() {   # scratch_release <name> <chart-dir> <migrate-job-name> <helm template args...>: the bench way to run a production chart (stage C4, T, G10): render, label EVERY object
  # (scratch/label.py: bench label, bench-role workload, c14-pg rw, priorityClass si-bench, explicit bench namespace), apply the migrate Job first (labelled: the NetworkPolicy lets only
  # c14-pg pods reach PostgreSQL), then the rest. No `helm install`: nothing of the release is unlabelled, so teardown L1 (Deployments, Jobs, CronJobs, pods by label) and L2 cover all of it.
  local name="$1" chart="$2" job="$3" label="$ROOT/deploy/si-loadgen/scratch/label.py"; shift 3
  need_yaml
  helm template "$name" "$chart" -n "$NSB" "$@" > "$LOCAL/$name-rendered.yaml" || { echo "helm template $name failed" >&2; return 1; }
  python3 "$label" --only-kind Job < "$LOCAL/$name-rendered.yaml" > "$LOCAL/$name-job.yaml" && python3 "$label" --skip-kind Job < "$LOCAL/$name-rendered.yaml" > "$LOCAL/$name-rest.yaml" || { echo "label.py refused the rendered chart $name" >&2; return 1; }
  KB delete job -l "streaminsight.io/bench=c14" --field-selector "metadata.name=$job" --ignore-not-found --wait=true >/dev/null 2>&1       # our own, labelled earlier run of the migrate Job (immutable template)
  K apply -f "$LOCAL/$name-job.yaml" >/dev/null && KB wait --for=condition=complete "job/$job" --timeout=300s >/dev/null || { echo "migrate Job $job of $name did not complete" >&2; return 1; }
  K apply -f "$LOCAL/$name-rest.yaml" >/dev/null
}
PGNS="${C14_PG_NS:-streaminsight-data}"; PGCLUSTER="${C14_PG_CLUSTER:-si-pg}"
pg_primary() {      # the CURRENT CNPG primary pod of the shared cluster (label cnpg.io/instanceRole=primary), never a hard-coded si-pg-1: after a failover the primary is another pod
  K -n "$PGNS" get pods -l "cnpg.io/cluster=$PGCLUSTER,cnpg.io/instanceRole=primary" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null
}
pg_ro() {           # pg_ro <database> <sql>: a READ-ONLY query on the primary. The session is the in-pod superuser over the local socket (the instance manager's own path, no Secret is read) but it is
  # forced read-only (default_transaction_read_only) with a 10 s statement timeout: it cannot change anything. Prints nothing and fails when there is no primary.
  local pod; pod="$(pg_primary)"; [ -n "$pod" ] || return 1
  K -n "$PGNS" exec "$pod" -c postgres -- env PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000" psql -U postgres -d "$1" -Atc "$2" 2>/dev/null
}
g_lower() { echo "$1" | tr 'A-Z' 'a-z'; }
