#!/usr/bin/env bash
# A1 setup packet (main session): PriorityClass, namespaces, quotas, cluster RBAC, then the bench chart. Includes approval of its own teardown (99-cleanup.sh level 3).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A1 "namespaces si-c14-bench/si-c14-cp, ResourceQuotas, PriorityClass si-bench, ClusterRoles, bench chart"
[ -f "$LOCAL/g0.json" ] || { echo "run 00-g0-preconditions.sh first" >&2; exit 2; }
: "${C14_TAG_LOADGEN:?}" "${C14_TAG_SC:?}" "${C14_TAG_PROBE:?}"
H="$(g0 .H)"; [ "$H" -ge 50 ] || { echo "H=$H < 50: stop and ask" >&2; exit 2; }
CPU_Q="$(python3 -c "print(max(1,int(0.8*($(g0 .allocatable_cpu_m)-$(g0 .nonbench_cpu_m))/1000)-8))")"
MEM_Q="$(python3 -c "print(max(1,int(0.8*($(g0 .allocatable_mem)-$(g0 .nonbench_mem))/2**30)-8+2))")"      # workload budget = 0.8 x free - 8 GiB (drive.MEM_MARGIN); +2 GiB for the infrastructure pods that the namespace quota counts too
POD_Q=$((H + 7)); [ "${C14_APPROVED_A5:-}" = yes ] && POD_Q=$((POD_Q + 10))      # the quota counts EVERY non-terminal pod of si-c14-bench: H workload pods + the 6 bench infrastructure pods + 1 free slot so the reaper CronJob can always start a pod (drive.admit: step + INFRA_PODS <= quota)
K apply -f "$ROOT/deploy/si-loadgen/platform/00-priorityclass.yaml" -f "$ROOT/deploy/si-loadgen/platform/10-namespaces.yaml" || { bad "platform apply"; finish; exit 1; }
POD_QUOTA="$POD_Q" CPU_QUOTA="$CPU_Q" MEM_QUOTA="${MEM_Q}Gi" envsubst < "$ROOT/deploy/si-loadgen/platform/20-quotas.yaml.tpl" | K apply -f - || bad "quota apply"
K apply -f "$ROOT/deploy/si-loadgen/platform/30-rbac.yaml" || bad "rbac apply"
# shellcheck disable=SC2046
helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts --install "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" $(images "$C14_TAG_LOADGEN" "$C14_TAG_SC" "$C14_TAG_PROBE") \
  --set "node=$NODE" --set "driver.plan.pods_at_g0=$(g0 .pods_at_g0)" --set "driver.plan.nonbench_cpu_m=$(g0 .nonbench_cpu_m)" --set "driver.plan.nonbench_mem=$(g0 .nonbench_mem)" \
  --set "driver.plan.allocatable_cpu_m=$(g0 .allocatable_cpu_m)" --set "driver.plan.allocatable_mem=$(g0 .allocatable_mem)" --set "driver.plan.quota_pods=$POD_Q" \
  --set "driver.plan.sleep_image=$ECR_REGISTRY/streaminsight/si-loadgen:$C14_TAG_LOADGEN" --set "guard.deadlineEpoch=$(( $(date +%s) + ${C14_DEADLINE_H:-72} * 3600 ))" ${C14_GUARD_IGNORE_NS:+--set-string "guard.ignoreNamespaces={$C14_GUARD_IGNORE_NS}"} && ok "bench chart installed" || bad "helm install"
wait_for 180 "bench NATS ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get deploy c14-nats -o json | jq -e '.status.readyReplicas==1' >/dev/null"
check "bench NATS streams created" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB wait --for=condition=complete job/c14-nats-setup --timeout=120s || ! kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get job c14-nats-setup"
check "guard running" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get deploy c14-guard -o json | jq -e '.status.readyReplicas==1' >/dev/null"
finish
