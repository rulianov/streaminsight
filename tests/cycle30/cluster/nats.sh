#!/bin/sh
# usage: nats.sh <nats cli args...>   (runs in the nats-box pod on the lab cluster)
KC=$HOME/.kube/k3s.yaml
exec kubectl exec -n streaminsight-data deploy/nats-box --kubeconfig=$KC -- nats --server nats://nats.streaminsight-data.svc:4222 "$@"
