# Changelog

## 2.0.0
- First release under the one product version. No functional change.

## 1.0.0
- Cycle 15: first release. DaemonSet sampler (hostNetwork, read-only `/sys/fs/cgroup` and node-disk mounts, no token) that publishes the KV values
  `<nodekey>` (`si.node.state` v1) and `<nodekey>.pods` (`si.node.pods` v1) to the bucket `NODE_STATE` every 5 s. See archive/cycles-0-25:docs/cycle15-implementation.md.
