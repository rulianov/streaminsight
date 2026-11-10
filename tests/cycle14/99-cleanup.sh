#!/usr/bin/env bash
# Cleanup levels (design section 12). IDEMPOTENT and a DRY RUN by default: it prints every target and acts only with --execute.
#   99-cleanup.sh [--level 1|2|3|12] [--execute]        default level 12 = L1 then L2.  L3 only with --level 3.
# Rules: every namespaced target must carry streaminsight.io/bench=c14 AND be in si-c14-bench / si-c14-cp (re-checked from the live object right before each delete; anything else is
# REFUSED); the only cluster-scoped / node targets are the named objects of A1 (PriorityClass, ClusterRoles/Bindings, namespaces), A2 (si-bench0) and A4 (kwok, fake nodes).
# L1 workload stop; L2 bench data (needs the results copied to .local/ first, schemas dropped from an allow-list); L3 by the main session ONLY (C14_MAIN_SESSION=yes).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
LEVEL=12; EXEC=no
while [ $# -gt 0 ]; do case "$1" in --level) LEVEL="$2"; shift 2;; --execute) EXEC=yes; shift;; *) echo "usage: 99-cleanup.sh [--level 1|2|3|12] [--execute]" >&2; exit 2;; esac; done
SCHEMAS="c14bench_metrics c14bench_alarms hs14scratch"
BENCH_SEL="streaminsight.io/bench=c14"
say() { if [ "$EXEC" = yes ]; then echo "DO   : $*"; else echo "WOULD: $*"; fi; }
allowed_ns() { case "$1" in "$NSB"|"$NSC") return 0;; *) return 1;; esac; }
# del <kind> <ns> <name>: re-fetch the object, refuse unless namespace and label are right
del() {
  local kind="$1" ns="$2" name="$3" labels
  allowed_ns "$ns" || { echo "REFUSED: $kind/$name in namespace $ns is not a bench namespace" >&2; return 1; }
  labels="$(K -n "$ns" get "$kind" "$name" -o json 2>/dev/null | jq -r '.metadata.labels["streaminsight.io/bench"]//""')"
  [ "$labels" = "c14" ] || { echo "REFUSED: $kind/$ns/$name is not labelled $BENCH_SEL" >&2; return 1; }
  say "delete $kind/$name -n $ns"
  [ "$EXEC" = yes ] && K -n "$ns" delete "$kind" "$name" --grace-period=5 --wait=false >/dev/null 2>&1
  return 0
}
list() { K -n "$1" get "$2" -l "$3" -o json 2>/dev/null | jq -r '.items[].metadata.name' 2>/dev/null; }

level1() {
  echo "== L1 workload stop"
  for ns in "$NSB" "$NSC"; do
    K get ns "$ns" >/dev/null 2>&1 || { echo "  namespace $ns does not exist: nothing to do"; continue; }
    if [ "$ns" = "$NSB" ] && K -n "$ns" get deploy c14-operator >/dev/null 2>&1; then say "scale deploy/c14-operator to 0 (no make-before-break while pods go)"; [ "$EXEC" = yes ] && K -n "$ns" scale deploy c14-operator --replicas=0 >/dev/null; fi
    for d in $(list "$ns" deploy "$BENCH_SEL,streaminsight.io/bench-role=workload"); do say "scale deploy/$d to 0 -n $ns"; [ "$EXEC" = yes ] && K -n "$ns" scale deploy "$d" --replicas=0 >/dev/null; done
    for c in $(list "$ns" cronjobs "$BENCH_SEL,streaminsight.io/bench-role=workload"); do del cronjob "$ns" "$c"; done       # a scratch CronJob would start new Jobs after the stop
    for j in $(list "$ns" jobs "$BENCH_SEL,streaminsight.io/bench-role=workload"); do del job "$ns" "$j"; done
    for p in $(list "$ns" pods "$BENCH_SEL,streaminsight.io/bench-role=workload"); do del pod "$ns" "$p"; done       # pods before CRs: no replacement starts
    [ "$ns" = "$NSB" ] && [ "$EXEC" = yes ] && K -n "$ns" patch cm c14-guard --type merge -p '{"data":{"state":"stopped"}}' >/dev/null 2>&1
  done
  echo "== L1 verification"
  for ns in "$NSB" "$NSC"; do left="$(list "$ns" pods "$BENCH_SEL,streaminsight.io/bench-role=workload" | wc -l | tr -d ' ')"; [ "$EXEC" = yes ] && { [ "$left" = 0 ] && ok "$ns: 0 workload pods" || bad "$ns: $left workload pods left (deleting, re-run)"; } || echo "  $ns: $left workload pod(s) would be deleted"; done
}

schemas_present() {     # read-only: the allow-listed scratch schemas that exist on the CURRENT primary (databases metrics, alarms, health); empty when none or when the primary cannot be read
  local db out="" r
  for db in metrics alarms health; do r="$(pg_ro "$db" "select nspname from pg_namespace where nspname in ('c14bench_metrics','c14bench_alarms','hs14scratch')")" || return 1; out="$out$r"$'\n'; done      # a failed query is UNKNOWN (return 1), never 'none'
  printf '%s' "$out" | grep -v '^$' | sort -u
  return 0
}

level2() {
  echo "== L2 bench data"
  if [ "$EXEC" = yes ]; then
    # A6 is checked BEFORE anything is deleted: when scratch schemas exist (or cannot be listed) and A6 is not approved, L2 stops here instead of ending half done
    if [ "${C14_APPROVED_A6:-}" != yes ]; then
      if PRESENT="$(schemas_present)"; then Q=ok; else Q=failed; fi
      if [ -n "$PRESENT" ] || [ "$Q" != ok ] || [ -z "$(pg_primary)" ]; then
        echo "REFUSED: L2 would leave scratch schema(s) in the shared PostgreSQL (${PRESENT:-primary not readable}) and A6 is not approved. Nothing was deleted. Set C14_APPROVED_A6=yes ONLY after the user approved packet A6, or delete the schemas first." >&2
        exit 3
      fi
    fi
    [ -s "$LOCAL/c14.jsonl" ] || { fetch_results; [ -s "$LOCAL/c14.jsonl" ] || { echo "REFUSED: the results are not copied to $LOCAL/c14.jsonl (the collector is gone or empty). Re-run after fetching, or set C14_NO_RESULTS=yes to delete anyway." >&2; [ "${C14_NO_RESULTS:-}" = yes ] || return 1; }; }
  else echo "  (L2 --execute first copies the collector's results to $LOCAL/c14.jsonl)"; fi
  for ns in "$NSB" "$NSC"; do
    K get ns "$ns" >/dev/null 2>&1 || continue
    for l in $(list "$ns" livesources "$BENCH_SEL"); do del livesources.streaminsight.io "$ns" "$l"; done
    for l in $(list "$ns" proberollouts.streaminsight.io "$BENCH_SEL"); do del proberollouts.streaminsight.io "$ns" "$l"; done
    for kind in deploy sts cronjob job svc networkpolicy pvc rolebinding role sa; do for o in $(list "$ns" "$kind" "$BENCH_SEL"); do
      [ "$kind" = pvc ] && [ "$o" = c14-results ] && [ "${C14_KEEP_RESULTS_PVC:-}" = yes ] && continue
      del "$kind" "$ns" "$o"; done; done
    for p in $(list "$ns" pods "$BENCH_SEL"); do del pod "$ns" "$p"; done
    for c in $(list "$ns" cm "$BENCH_SEL"); do [ "$c" = c14-guard ] && continue; del cm "$ns" "$c"; done
  done
  for rel in c14-metrics c14-alarm; do helm --kubeconfig="$KUBECONFIG_PATH" -n "$NSB" status "$rel" >/dev/null 2>&1 && { say "helm uninstall $rel -n $NSB (scratch release)"; [ "$EXEC" = yes ] && helm --kubeconfig="$KUBECONFIG_PATH" -n "$NSB" uninstall "$rel" >/dev/null; }; done
  helm --kubeconfig="$KUBECONFIG_PATH" -n "$NSB" status "$RELEASE" >/dev/null 2>&1 && { say "helm uninstall $RELEASE -n $NSB (bench chart: NATS, guard, collector, reaper, nodeprobe)"; [ "$EXEC" = yes ] && helm --kubeconfig="$KUBECONFIG_PATH" -n "$NSB" uninstall "$RELEASE" >/dev/null; }
  # schemas: only from the allow-list, only with A6 (shared PostgreSQL); the primary is resolved NOW (never a hard-coded si-pg-1)
  for s in $SCHEMAS; do say "DROP SCHEMA IF EXISTS \"$s\" CASCADE (shared PostgreSQL primary, allow-listed name)"; done
  if [ "$EXEC" = yes ]; then
    if [ "${C14_APPROVED_A6:-}" != yes ]; then echo "  A6 not approved: no DROP SCHEMA (nothing present, as checked above)"; return 0; fi
    approve A6 "DROP SCHEMA of the allow-listed scratch schemas in the shared PostgreSQL"
    PRIMARY="$(pg_primary)"; [ -n "$PRIMARY" ] || { bad "no CNPG primary found: schemas NOT dropped"; return 1; }
    for s in $SCHEMAS; do
      case "$s" in c14bench_metrics|c14bench_alarms|hs14scratch) ;; *) echo "REFUSED schema $s" >&2; continue;; esac
      for db in metrics alarms health; do K -n "$PGNS" exec "$PRIMARY" -c postgres -- psql -U postgres -d "$db" -v ON_ERROR_STOP=1 -c "DROP SCHEMA IF EXISTS \"$s\" CASCADE" >/dev/null 2>&1; done
    done
  fi
}

level3() {
  echo "== L3 cluster-scoped objects (MAIN SESSION only)"
  [ "${C14_MAIN_SESSION:-}" = yes ] || { echo "REFUSED: L3 is run by the main session only (C14_MAIN_SESSION=yes)" >&2; exit 3; }
  [ "$EXEC" = yes ] && approve A1 "L3 teardown of the A1 objects (namespaces, PriorityClass, ClusterRoles, bindings)"
  for n in $(K get nodes -l "type=kwok,$BENCH_SEL" -o name 2>/dev/null); do say "delete $n (kwok fake node; bound fake pods are garbage collected)"; [ "$EXEC" = yes ] && { approve A4 "delete fake nodes"; K delete "$n" --wait=false >/dev/null 2>&1; }; done
  if [ -d "$ROOT/deploy/si-loadgen/kwok" ]; then say "kubectl delete -f deploy/si-loadgen/kwok/ (kwok controller, CRDs, ClusterRole, stage-fast)"; [ "$EXEC" = yes ] && { approve A4 "remove kwok"; K delete -f "$ROOT/deploy/si-loadgen/kwok/" --ignore-not-found >/dev/null 2>&1; }; fi
  for o in "clusterrolebinding/source-controller-si-c14-bench" "clusterrolebinding/si-c14-guard-read" "clusterrolebinding/si-c14-metrics-reader" "clusterrolebinding/si-c14-kwok-controller" "clusterrolebinding/$NSB-c14-hs-nodes" "clusterrole/source-controller-si-c14" "clusterrole/si-c14-guard-read" "clusterrole/si-c14-metrics-reader" "clusterrole/si-c14-kwok-controller" "clusterrole/$NSB-c14-hs-nodes" "priorityclass/si-bench"; do
    lab="$(K get "$o" -o json 2>/dev/null | jq -r '.metadata.labels["streaminsight.io/bench"]//""')"
    [ "$lab" = c14 ] && { say "delete $o"; [ "$EXEC" = yes ] && K delete "$o" --wait=false >/dev/null 2>&1; } || echo "  $o: absent or not labelled, skipped"
  done
  for ns in "$NSB" "$NSC"; do lab="$(K get ns "$ns" -o json 2>/dev/null | jq -r '.metadata.labels["streaminsight.io/bench"]//""')"; [ "$lab" = c14 ] && { say "delete namespace $ns"; [ "$EXEC" = yes ] && K delete ns "$ns" --wait=false >/dev/null 2>&1; }; done
  if node_sh "ip link show si-bench0" >/dev/null 2>&1; then say "ssh $NODE_SSH: sudo ip link del si-bench0 (A2)"; [ "$EXEC" = yes ] && { approve A2 "remove the dummy interface"; node_sh "sudo ip link del si-bench0" && ok "si-bench0 removed"; }; fi
  [ "${C14_APPROVED_A3:-}" = yes ] && say "restore net.core.netdev_max_backlog to the recorded value (A3 was used): do it by hand from .local/a3-before.txt"
  [ "$EXEC" = yes ] && { echo "== L3 verification"; n="$(K get nodes --no-headers | wc -l | tr -d ' ')"; [ "$n" = 1 ] && ok "kubectl get nodes = 1" || bad "nodes: $n"; K get ns "$NSB" >/dev/null 2>&1 && echo "  (namespace $NSB is Terminating: re-check)" || ok "namespaces gone"; }
}

[ "$EXEC" = yes ] && echo "EXECUTING level $LEVEL" || echo "DRY RUN (nothing will change; add --execute)"
case "$LEVEL" in 1) level1;; 2) level2;; 12) level1; level2;; 3) level3;; *) echo "bad level" >&2; exit 2;; esac
[ "$EXEC" = yes ] && finish || exit 0
