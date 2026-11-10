Cycle 14 platform objects (approval A1). Cluster-scoped or namespace-creating, so they are applied by the MAIN SESSION only, and removed by `tests/cycle14/99-cleanup.sh --level 3`.
Nothing here is applied by the coder or by a gate script without `C14_APPROVED_A1=yes`.

    kubectl apply -f deploy/si-loadgen/platform/00-priorityclass.yaml -f deploy/si-loadgen/platform/10-namespaces.yaml
    POD_QUOTA=<H from G0> CPU_QUOTA=<..> MEM_QUOTA=<..> envsubst < deploy/si-loadgen/platform/20-quotas.yaml.tpl | kubectl apply -f -
    kubectl apply -f deploy/si-loadgen/platform/30-rbac.yaml

Every object carries `streaminsight.io/bench=c14`.
