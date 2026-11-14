# The fake node's kubernetes.io/os label is `kwok-fake` (not `linux`) on purpose: DaemonSets that tolerate every taint (kube-system/csi-nfs-node) select
# kubernetes.io/os=linux, so they never place a pod on a fake node and the shared DaemonSet status is untouched (user decision 2026-11-13: C2-C4 are not skipped).
# One kwok fake node; `envsubst` fills KWOK_NODE (c14-kwok-0 .. c14-kwok-4, tests/cycle14/common.sh ensure_fake_nodes). Not applied by `kubectl apply -f deploy/si-loadgen/kwok/` (the .tpl suffix is
# ignored there). HAND-WRITTEN from the kwok docs ("Manage Nodes and Pods"), UNVERIFIED. allocatable pods 1,100 per node, cpu 1000 and memory 1000Ti so requests (operator-sized, ~125m each) never limit scheduling: 2,000 pods need 2 nodes, 5,000 need 5.
apiVersion: v1
kind: Node
metadata:
  name: ${KWOK_NODE}
  annotations: { node.alpha.kubernetes.io/ttl: "0", kwok.x-k8s.io/node: fake }
  labels: { type: kwok, kwok.x-k8s.io/node: fake, kubernetes.io/hostname: "${KWOK_NODE}", kubernetes.io/os: kwok-fake, kubernetes.io/arch: amd64, node-role.kubernetes.io/agent: "", streaminsight.io/bench: c14 }
spec:
  taints: [{ key: kwok.x-k8s.io/node, value: fake, effect: NoSchedule }]
status:
  allocatable: { cpu: "1000", memory: 1000Ti, pods: "1100" }
  capacity: { cpu: "1000", memory: 1000Ti, pods: "1100" }
  nodeInfo: { architecture: amd64, bootID: "", containerRuntimeVersion: "", kernelVersion: "", kubeProxyVersion: fake, kubeletVersion: fake, machineID: "", operatingSystem: linux, osImage: "", systemUUID: "" }
  phase: Running
