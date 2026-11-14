# A1. API-server-enforced backstop that works even if every bench process misbehaves. Rendered with envsubst from the G0 numbers:
#   POD_QUOTA = H + 6 = 225 - (pods at G0) (never above 235 - pods at G0 with A5): the quota counts every non-terminal pod of si-c14-bench, the 6 infrastructure pods included, so H workload pods fit exactly (si_loadgen.drive.admit: step pods + 6 <= quota)   CPU_QUOTA = 0.8 x free allocatable CPU - 8   MEM_QUOTA = 0.8 x free allocatable memory - 8Gi
apiVersion: v1
kind: ResourceQuota
metadata: { name: c14-ceiling, namespace: si-c14-bench, labels: { streaminsight.io/bench: c14 } }
spec:
  hard:
    pods: "${POD_QUOTA}"
    requests.cpu: "${CPU_QUOTA}"
    requests.memory: "${MEM_QUOTA}"
---
apiVersion: v1
kind: ResourceQuota
metadata: { name: c14-ceiling, namespace: si-c14-cp, labels: { streaminsight.io/bench: c14 } }
spec:
  hard: { pods: "5100" }        # pod count only: the operator sizes fake pods from its model (~125m/125Mi each), which no CPU/memory quota could admit at 5,000; kwok pods use no real node resources
