# Test log: docs/install-guide-k8s.md on a shared multi-node RKE2 cluster

Date: 2026-11-26 (host clock UTC; run 01:11 to 02:06 UTC, about 55 minutes). Scope chosen by the user: namespaced install on worker01/worker02 only. Profile `legacy-free`, release 1.5 tags from `deploy/release/release-1.5.env`, images from the private ECR (`123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/*`). No image was built. The guide file and every repo file were left unchanged; this log is the only file written.

Verdict in one line: the 18 releases install and run on a 2-worker RKE2 cluster after 4 platform substitutions and 3 workarounds (all listed), PostgreSQL (2 instances), NATS (3 members), probe pods, KEDA jobs and RWX storage work across both nodes, failover times were measured, and the cluster was returned to its baseline (empty diff). Gateway/routes, node sysctl/kubelet settings, multicast and listener probes, node drain and real NFS CSI were NOT verified.

## 1. Environment and baseline

| Item | Value |
|---|---|
| Cluster | RKE2 v1.36.2+rke2r1, Rocky Linux 9.5 nodes, 589 days old, shared with other teams (Studio/VDCM, ingress-nginx, cert-manager, registries, dashboards, vsm, mso, ...) |
| Nodes | master01-03 (control plane, taint etcd NoExecute), vdcm-w01..w04, worker01 (198.19.245.121), worker02 (198.19.245.122). Note: the baseline shows vdcm-w01..w04 as `Ready` (the briefing said NotReady). They were not touched. |
| Used nodes | worker01 and worker02 only (72 CPU, about 187 GiB each, allocatable pods 110) |
| Client host | `ssh root@198.51.100.59`: kubectl v1.31.3, helm v4.0.4 (guide reference: kubectl v1.37.2, helm v4.3.1), aws CLI present but not used (ECR token piped from this Mac) |
| CNI / policy | canal (NetworkPolicy enforced). Pre-existing MutatingAdmissionPolicy `dns-ndots-config` (205 days old) on Deployments/StatefulSets/DaemonSets |
| Storage | no StorageClass, 27 hostPath/NFS PVs of other teams (an NFS PV to 198.19.245.125 proves NFS client works on at least one node) |
| Gateway API | CRDs present, no GatewayClass, no Gateway controller. CRD `helmchartconfigs.helm.cattle.io` present (see Guide fix 1). |
| Baseline | taken before any change, on the host `/opt/si-trial/baseline/` and in the Mac scratchpad `/private/tmp/claude-501/-Users-rulianov-AppDevelopment-Claude-streaminsight/ff8aa490-7f37-4225-818e-5102f3da1736/scratchpad/si-trial-baseline/` (413 cluster-scoped objects, 13 Helm releases, 183 pods, 61 ds/deploy/sts, 10 nodes with labels). Extra file `objects-extra-map.txt` was added after the first diff because the original object list did not include MutatingAdmissionPolicy kinds. |
| Repo files used | copied by `tar | ssh` to `/opt/si-trial/deploy` (charts, `deploy/platform`, `deploy/site`, `deploy/release`, `si-release.sh`); site-file edits were made on the host copy only. |
| Pinning mechanism | `streaminsight.io/trial=true` (and `streaminsight.io/probe=true`) on worker01/worker02. 12 of the 18 charts have no `nodeSelector` value, so a trial-only MutatingAdmissionPolicy `si-trial-pin-nodes` (bound by `namespaceSelector` to namespaces labelled `streaminsight.io/trial=true`) added the nodeSelector to every Pod created in our namespaces. Where a chart has the value (source-controller, notification-service, health-service, report-service, node-agent, probe-worker, CNPG, KEDA, NATS) it was also set through `/opt/si-trial/values/pin-<release>.yaml` (appended by a `helm` shim in PATH). |

Fixture components that are not part of the guide (needed because the cluster has no storage and no admission-level pinning): MutatingAdmissionPolicy with 3 mutations (nodeSelector; hostPath `/var/lib/streaminsight/thumbnail-slots` redirected to `/opt/si-trial/streaminsight/thumbnail-slots`; strip `appArmorProfile: RuntimeDefault`), rancher local-path-provisioner v0.0.32 (StorageClass `local-path`, directory `/opt/si-trial/local-path` on the workers), nfs-ganesha external provisioner v4.0.8 (`registry.k8s.io/sig-storage/nfs-provisioner`, StorageClass `nfs`, backing store emptyDir 40 Gi) in `streaminsight-data`. Both StorageClasses are not default. Trial copies of namespaces (trial label, no `streaminsight-build`), PriorityClass (`preemptionPolicy: Never`), `cluster.yaml` (2 instances) and `streams.yaml` (3 replicas) were used.

## 2. Step table

| # | Guide step | Result | Evidence / time |
|---|---|---|---|
| A1 | Read guide, list k3s/Traefik/single-node assumptions | PASS | section 4 below |
| A2 | Baseline recorded (limit 1) | PASS | files above |
| B1 | Server dry-run namespaces, PriorityClass, CRDs, VAP, Gateway | PASS | all accepted; Gateway dry-run `created (server dry run)` although no GatewayClass exists |
| B2 | `helm install --dry-run=server` for all 18 charts with the plan commands | PASS | 18 of 18 `STATUS: pending-install`, 34 s (`si-release.sh plan` prints 18 installs) |
| B3 | `deploy/platform/install.sh --dry-run` | PASS with finding | script treats RKE2 as k3s: prints `helmchartconfig.helm.cattle.io/traefik created (dry run)` in `kube-system` (Guide fix 1) |
| 3.2 | Node sysctl, `max-pods=250`, labels | BLOCKED / partial | sysctl and kubelet changes forbidden: `allocatable.pods` stays 110, `net.core.rmem_max` not checked (no node access). Labels `streaminsight.io/trial=true`, `streaminsight.io/probe=true` set on both workers; `multicast`/`if-media` not set (no multicast) |
| 3.3 | Namespaces and PriorityClass | PASS (deviation) | trial copies, 3 app namespaces + `cnpg-system` + `keda` pre-created with the trial label |
| 3.4 | Storage (fast RWO + RWX) | PASS with fixture | local-path-provisioner and nfs-ganesha provisioner. Cross-node RWX smoke test: pod on worker01 (uid 65534) and pod on worker02 (uid 10001) wrote to the same PVC (mount `nfs4 vers=4.1`). Real NFS CSI path (`INSTALL_NFS_CSI`, `fix-nfs-csidriver.sh`) UNVERIFIED |
| 3.5 | Gateway API controller | SKIPPED | none on the cluster, out of scope |
| 4.1 | Pull secret | PASS (deviation) | `ecr-pull` created in staging and ingest from the Mac token via stdin (`kubectl create secret generic --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/dev/stdin`); `si-release.sh pull-secret` was not used (needs aws credentials on the machine running it and puts the token on a command line) |
| 5.1 | CRDs `livesources`, `proberollouts`, VAP `si-source-secrets-guard` | PASS | server-side apply, `established` in 1 s |
| 5.9 | CNPG operator 0.29.1 | PASS | 20 s, pinned by `nodeSelector` |
| 5.10 | Role secrets | PASS | 10 secrets in under 5 s |
| 5.11 | `si-pg` | PASS (deviation: 2 instances, required anti-affinity, local-path) | Ready 113 s after apply (01:21:59 to 01:23:52): si-pg-1 on worker02, si-pg-2 on worker01 |
| 5.13 | NATS 2.15.2 + streams | PASS (deviation: 3 replicas, R3 streams) | Helm 55 s; bootstrap Job 16 s; streams EVENTS, TELEMETRY and 5 KV buckets present; members nats-0 worker01, nats-1 and nats-2 worker02 |
| 5.14 | KEDA 2.21.0 | PASS | 46 s; operator, metrics server, webhooks on workers; APIService `external.metrics.k8s.io` available |
| 5.8 | Gateway object | SKIPPED | no GatewayClass |
| 6.1 s2 | `si-release.sh media-storage` | PASS after fixture fix | size 50Gi (the provisioner refuses 500Gi: node has 79 GB free). Job failed with `chmod: .: Operation not permitted` (ganesha export root); a trial copy without `.` in the `chmod` completed in 6 s |
| 6.1 s4 | `si-release.sh install` (18 releases, `PROFILE=legacy-free RWX_CLASS=nfs APPARMOR_UNCONFINED=false`) | PASS after 1 workaround | 01:36:14 to 01:50:17 (14 m 03 s). node-agent took 257 s because kubelet rejected its pods (Guide fix 5); without that about 9 min. Per release seconds: web-ui 10, pq-service 90, media-batch 47, media-inspector 48, media-catalog 26, ts-analysis 24, alarm 24, scte35 34, metrics 45, source-registry 15, probe-gateway 27, probe-worker 19, source-controller 21, notification 49, node-agent 257, health 36, media-ingest 37, report 34 |
| 6.1 s5 | `si-release.sh status` | PASS | desired = running for all 18 |
| 6.3 | Expected Ready counts | PASS | staging: web-ui 2/2, source-registry-api 2/2, probe-gateway 2/2, source-controller 2/2, alarm api 2/2 + ingest 1/1, scte35 api 2/2 + ingest 1/1, metrics api 2/2 + writer 1/1, notification 2/2, report 2/2; ingest: pq-api, media-batch-api, media-inspector-api, media-catalog-api, ts-analysis-api 2/2, media-ingest 1/1, health-service 2/2, DaemonSets probe-worker-node 2 and node-agent 2; 6 ScaledJobs READY True |
| 7.1 | Time zone | PASS | `POST /v1/notifications/settings {"timezone":"zone:Europe/Paris"}` returns 200, effective `Europe/Paris`; reset to `server` gives `America/New_York` |
| 7.2 | XLSX import | SKIPPED | inputs added with `POST /api/streams` instead |
| 7.2 | Add inputs, probes start | PASS | `trial1`, `trial2` = `srt://198.19.245.128:55001/55002` (caller). LiveSource phase Running in 9 s, probe pods `probe-ls-trial*` Running, pinned to workers, 20.0 Mb/s each, `/api/status` shows `running`, 0 sync/CC errors, `/api/health` inputs `live: 2` |
| 7.3 | Notification status | PASS (partial) | leader present, `nats: true`, outbox 0. The `status` field the guide expects was not visible in the part of the reply that was recorded (UNVERIFIED) |
| 7.4/7.5 | 30 s group capture, 2 inputs | PASS | `POST /api/capture` record 30 s + `companions`; two files of 74,997,712 bytes each, same stamp and `-gdcec37` suffix; thumbnail first answer HTTP 202 then 200 JPEG (10,508 B). HTTP status of the capture POST was not recorded (guide says 202) |
| 7.4 | Automatic analysis | PASS | analyses 1000000 and 1000001 `complete`; the three ts-analysis worker Jobs ran on worker01 and read files written by probes on worker02 (cross-node RWX proven) |
| 7.6 | Upload | PASS (API path, not the UI dialog) | tus: `POST /v1/uploads` (metadata filename, target `uploads`, title, description, role `capture`, tags) 201, `PATCH` of 8,999,936 B 204 with `X-SI-Analysis-Id: 1000002`, analysis complete. Captures and upload deleted afterwards through the API (`DELETE /api/capture` with JSON body, `DELETE /api/library/file`); library empty |
| 9 | Verify table | see section 3 | |
| E | Drills | PASS | section 5 |
| F | Cleanup and diff | PASS | section 7 |

## 3. Guide section 9 checks (each run on the live install)

| Row | Result | Observed |
|---|---|---|
| 1 legacy releases | PASS | 0 |
| 2 Helm releases | PASS | 18 StreamInsight + cnpg, keda, nats, all `deployed` |
| 3 unhealthy pods | PASS | none (later `scte35-service-ingest` restarted 2 times after the PostgreSQL drill, as the guide documents) |
| 4 Gateway | SKIPPED | no controller |
| 5 routes | PARTIAL | 16 HTTPRoutes created (15 services plus `health-service-db`), none named legacy-core, none `/`-catch-all; acceptance by a Gateway UNVERIFIED |
| 6 UI | PASS | via port-forward `/` 200, 139,420 bytes |
| 7 `/api/health` | PASS | 200 |
| 8 `/api/status` | PASS | 0 streams before, 2 after |
| 9 route coverage | PASS with caveat | 200: `/api/alarms/summary`, `/api/scte35/facets`, `/api/analyses`, `/api/files`, `/api/pq/files`, `/api/notifications`, `/api/metrics`, `/api/library`, `/api/interfaces` (empty list `[]`, cause not investigated). `/api/reports` answers 404 `{"error":"unknown report route"}` and `/api/ingest` 404 `{"error":"not found"}`: a service answered, but the guide's "not the controller's 404 text" test cannot tell them apart (Guide fix 11). `GET /api/streams` is 404 on both probe-gateway and source-registry (no list route) |
| 10 PostgreSQL | PASS | `Cluster in healthy state`, 2 instances |
| 11 Databases | PASS | 12 rows, all `applied: true` |
| 12 migrate Jobs | PASS with note | 14 minutes after install only `si-media-init` was left; the hook Jobs were already cleaned up |
| 13 ScaledJobs | PASS | 6 of 6 READY True |
| 14 HPAs | PASS | 10 HPAs with CPU targets filled (metrics-server present) |
| 15 NATS streams and KV | PASS | EVENTS, TELEMETRY; 5 buckets |
| 16 NODE_STATE | PASS | keys `worker01`, `worker01.pods`, `worker02`, `worker02.pods` |
| 17 PVCs | PASS | all Bound (si-media 50Gi in place of 500Gi) |
| 18 Leases | PASS | one holder each for source-controller and notification-service |
| 19 LiveSources | PASS | `ENGINE probe`, Running |
| 20 Telemetry | PASS | message count rose (1134 to 1145 in 5 s) |
| 21 probeImage | PASS | ends with `probe-worker:1.4.0-1ba9971` |
| 22 status | PASS | 18 of 18 equal |
| 23 EVENTS subjects | PASS | `si.v1.scte35.>`, `analysis.>`, `alarm.>`, `health.>` only |

Section 8 checklist: DaemonSets one pod per node (PASS); labels (PASS); RWX writable by 65534 and 10001 from both nodes (PASS); image pull from both nodes (PASS, no ImagePullBackOff); sysctl and `max-pods` (BLOCKED); NetworkPolicy CIDRs (PASS: 4 policies, no blocked traffic seen; control-plane CIDRs were the three master addresses); `relocate.enabled=true` accepted by the operator (no crash; relocation itself not exercised because drain/cordon are not allowed).

## 4. Deviations from the guide (all)

1. Platform step run by hand, command by command, not through `deploy/platform/install.sh` (it cannot run here: Guide fixes 1 and 2). Same Helm chart versions, same values files plus trial overlays.
2. Namespaces from a trial copy (trial label, no `streaminsight-build`, `cnpg-system` and `keda` pre-created). Not re-applying `deploy/namespaces.yaml` afterwards matters: a later client-side apply of the original would drop the trial label.
3. PriorityClass `si-probe` with `preemptionPolicy: Never` (the original preempts lower classes, which on a shared cluster could evict other teams' pods; Guide fix 9).
4. PostgreSQL: `instances: 2`, `podAntiAffinityType: required`, node selector, storage class `local-path`, AppArmor patch removed (`APPARMOR_UNCONFINED=false`), as `install.sh` would do.
5. NATS: `config.cluster.enabled=true`, 3 replicas, soft spread by `kubernetes.io/hostname` (result 1 + 2). The brief said "as many as fit with anti-affinity"; with 2 usable nodes a 2-member JetStream cluster has no fault tolerance, so 3 members with soft spread were used (losing worker02 would lose quorum). Streams created with `--replicas 3` and `"num_replicas":3` (7 occurrences replaced in a copy of `streams.yaml`).
6. Storage fixture (see section 1) instead of k3s `local-path` and an external NFS server. `SI_MEDIA_SIZE=50Gi`. `si-media-init` run from a trial copy without `.` in the `chmod`.
7. ECR secret created from stdin, not by `si-release.sh pull-secret`.
8. Site files (host copy only): `apiServerCidrs` set to the three master addresses 198.19.245.193-195/32, `nodeCidrs` to 198.19.245.121-122/32, `publicHost` and FTP masquerade to 198.19.245.121, `uploadServers.sftp/ftp/smb.enabled=false`, node-agent `nodeDisks` hostPath `/opt/si-trial/local-path`. Diff kept in the scratchpad (`trial-artifacts/site-values.diff`).
9. Per-release pins through the shim: nodeSelector for 6 charts; probe-worker `nodePrep.hostDir=/opt/si-trial/streaminsight`; source-controller `config.relocate.enabled=true` (guide section 8) and `config.apparmorUnconfined=false` (probe pods without AppArmor profile).
10. Gateway, Traefik config, HTTPRoute acceptance, XLSX import, SFTP/FTP/SMB upload servers, multicast and listener probes, `pg_dump` CronJobs, ECR refresh CronJob, notification destinations: not tested.
11. Access through `kubectl port-forward` to 15 Services (bound to 127.0.0.1 on the host), stopped at the end.
12. node-agent runs `hostNetwork` with hostPort 9479 and a read-only hostPath mount of `/sys/fs/cgroup` on both workers (the chart's normal behaviour; judged read-only, no node change). `nodeDisks` pointed at our own directory.

## 5. Drill results (own pods only; no drain, cordon or taint)

| Drill | Command | Result | Time |
|---|---|---|---|
| Probe pod delete (`trial2`, worker02) | `delete pod probe-ls-trial2-...` | operator created `...-b` (make-before-break name) on worker02, LiveSource stayed Running, status `running` | replacement Ready 3.75 s, status running 3.9 s (status may be stale up to its TTL, so this is an upper-bound check on the pod, not on telemetry). A first run on `trial1` (timing lost: `bc` missing) put the replacement on worker01, so probes move between workers |
| source-controller leader | `delete pod <lease holder>` (worker02) | other replica (worker01) took the Lease | hand-over 3.0 s; Deployment 2/2 again 4.3 s (documented target <= 20 s) |
| notification-service leader | same (worker01) | other replica (worker02) became leader | hand-over 8.2 s; 2/2 in 8.4 s (documented 8-17 s) |
| NATS member that leads TELEMETRY (nats-2) | `delete pod nats-2` | leader moved to nats-0, sequence continuous (507 to 520) | not timed |
| NATS member that leads TELEMETRY (nats-0, worker01) | `delete pod nats-0` | new stream leader nats-1, no failed `stream info` poll, messages 545 to 639 with contiguous sequence | usable on a new leader after 2.1 s; replacement pod Ready after 41 s (graceful shutdown) |
| PostgreSQL primary (si-pg-1, worker02) | `delete pod si-pg-1` | `si-pg-2` (worker01) promoted, `si-pg-rw` endpoint moved, si-pg-1 rejoined as replica on worker02 | the old primary kept serving for 184 s (CNPG smart shutdown wait, default 180 s); promotion at 185.4 s, endpoint at 185.5 s, one failed 3 s poll of an API read at 184 to 188 s, cluster healthy 2/2 at 198 s. `scte35-service-ingest` restarted 2 times and health-service logged `PoolTimeout`/`connection timeout`, both self-healed |
| probe-gateway on both workers | `get deploy` | HPA minimum is 2: 2/2 already one pod per worker. A manual `kubectl scale` would be reverted by the HPA and was not run | n/a |
| Spread | `get pods -o wide` | every 2-replica Deployment has one pod on each worker (default scheduler spread, no anti-affinity in the charts); ts-analysis worker Jobs ran on worker01, probes on both | n/a |

Not done (not allowed or not possible): node drain/cordon, loss of a whole worker (would lose NATS quorum when worker02 goes, because two of three members sit there), relocation of multicast probes, listener probes.

## 6. Guide fixes (exact change)

1. Section 3.5 and 5 (step 7), also `deploy/platform/install.sh`: k3s is detected by the CRD `helmchartconfigs.helm.cattle.io`, which RKE2 also ships. On this cluster `install.sh --dry-run` printed `helmchartconfig.helm.cattle.io/traefik created (dry run)` in `kube-system`; a real run would create a HelmChartConfig for a Traefik that does not exist here and then fail at `rollout status deploy/traefik`, and on a cluster with a real `rke2-traefik` it would reconfigure the owner's Traefik. Add to section 5, before the `install.sh` command: "Do not run `install.sh` on RKE2 or on any cluster that has its own ingress: it applies `gateway/traefik-config.yaml` whenever the CRD `helmchartconfigs.helm.cattle.io` exists. Run the steps of the table in section 5 one by one instead, or set `SKIP_TRAEFIK_CONFIG=true` (after the patch in section 7, S2)."
2. Section 5, table row 8 and the text under it: `install.sh` has no switch to skip the Gateway; with no GatewayClass it stops at `kubectl wait gatewayclass/<class>` (300 s) before CNPG, NATS and KEDA (read from the script, the real script was not run). Add: "On a cluster without a Gateway controller skip row 6 to 8 (set `INSTALL_GATEWAY=false` after the patch in S2, or run rows 9 to 14 by hand)."
3. Section 2.3 row "Data" and section 8, replace the "(inferred, verify)" notes with the verified recipe. PostgreSQL: in `cluster.yaml` set `instances: 2` (3 with three nodes) and add under `spec`: `affinity: {enablePodAntiAffinity: true, topologyKey: kubernetes.io/hostname, podAntiAffinityType: required}`. NATS values: `config.cluster: {enabled: true, replicas: 3}` and `podTemplate.topologySpreadConstraints: {kubernetes.io/hostname: {maxSkew: 1, whenUnsatisfiable: ScheduleAnyway}}`. In `deploy/platform/nats/streams.yaml` replace `--replicas 1` by `--replicas 3` and `"num_replicas":1` by `"num_replicas":3` (7 occurrences). State the limit: with 2 nodes a 3-member NATS or a 2-member PostgreSQL survives a pod loss but not necessarily a node loss.
4. Section 3.4: add "A test cluster without any StorageClass needs a fast RWO class (any local-path provisioner with a node directory) and an RWX class. Verified: an in-cluster nfs-ganesha server with an external provisioner works as RWX across two nodes (mount `nfs4 vers=4.1`); the provisioner refuses claims larger than its free space, so lower `SI_MEDIA_SIZE`. The kubelet needs the NFS client (it had it)." Add a troubleshooting row: "`si-media-init` fails with `chmod: .: Operation not permitted` | the export root is not owned by uid 65534 | the directory is already 0777; use a Job without `.` in `chmod` or fix ownership on the server".
5. Section 3.2, AppArmor paragraph: add "On nodes without AppArmor (RHEL, Rocky, Alma; check `cat /sys/module/apparmor/parameters/enabled`) kubelet rejects every pod that asks for `appArmorProfile: RuntimeDefault` (`Cannot enforce AppArmor: AppArmor is not enabled on the host`, pod status `AppArmor`). The node-agent chart hardcodes `RuntimeDefault`, so `helm install node-agent --wait` hangs for the whole timeout (5 min). Pods with `Unconfined` start normally (ts-analysis worker Jobs, media-inspector, probe pods with the profile omitted ran). Workaround until the chart is fixed: none through values (see S1)."
6. Section 2.3 table "Node-pinned components", row "SRT/RIST caller probe pods": replace "no node selector in the pod template (inferred, verify)" with "no node selector; the pod template baked into the probe-worker/source-controller image mounts hostPath `/var/lib/streaminsight/thumbnail-slots` (type `Directory`) on whatever node the scheduler picks. The path is not a chart value: `probe-worker` `nodePrep.hostDir` changes only the DaemonSet. Every node that may run a probe needs the label `streaminsight.io/probe=true` AND the default path; confirmed on both workers (probes landed on worker01 and worker02)."
7. Section 2.3, add a row "Pinning to a subset of nodes (shared cluster)": "Only source-controller, notification-service, health-service, report-service, node-agent and probe-worker (DaemonSet) have a `nodeSelector` value. web-ui, pq-service, media-batch, media-inspector, media-catalog, ts-analysis, alarm-service, scte35-service, metrics-service, source-registry, probe-gateway, media-ingest have none, and neither do the probe pods and the KEDA jobs. On a shared cluster use a namespace-scoped admission policy (as in this test) or taint the nodes you do not want."
8. Section 3.6, edit list: add "On a cluster with several control-plane nodes `apiServerCidrs` must list every address of `kubectl get endpoints kubernetes` (three here); `nodeCidrs` one /32 per node that can run the pods. In `media-ingest.values.yaml` the three upload servers are enabled and the chart default `serviceType: LoadBalancer` creates three LoadBalancer Services with 20 passive-FTP ports at install time; on a cluster with a load-balancer controller that requests real addresses. Set `uploadServers.sftp.enabled`, `ftp.enabled` and `smb.enabled` to `false` unless you want them, and do not set `serviceType: ClusterIP` (the template then renders `externalTrafficPolicy: Local`, which a ClusterIP Service rejects; verified with `helm template`)."
9. Section 3.3 and 5 row 2: add a caution "`si-probe` is `preemptionPolicy: PreemptLowerPriority` with value 100000. On a cluster shared with other teams a Pending probe can evict their pods that run at priority 0. Use `preemptionPolicy: Never` there (this test did)."
10. Section 4.1: replace the single-sentence description of `pull-secret` with "`pull-secret` calls `aws ecr get-login-password` on the machine that runs the script, so that machine needs ECR credentials. The script passes the token with `--docker-password=` (it is visible in `ps` on that host for the duration of the call). From a shared host create the secret from stdin instead: build a `dockerconfigjson` document on a trusted machine and run `kubectl -n <ns> create secret generic ecr-pull --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/dev/stdin`".
11. Section 9 row 9: replace "none returns the controller's 404 text (a service answers)" by "HTTP 200 for `/api/alarms/summary`, `/api/scte35/facets`, `/api/analyses`, `/api/files`, `/api/pq/files`, `/api/notifications`, `/api/metrics`, `/api/library`; `/api/reports` and `/api/ingest` answer a JSON 404 from the service (`{"error":"unknown report route"}`, `{"error":"not found"}`), the controller's own 404 is plain text `404 page not found`". Add that `GET /api/streams` has no list route (404 on probe-gateway and source-registry); the stream list is in `/api/status`.
12. Section 7.6: `si_curl -s http://$GW/api/library | jq 'length'` returns 4 (the number of keys). Replace with `jq '.files | length'` and delete "(response shape not verified, inferred, verify)": the shape is `{"roots":[...],"files":[...],"facets":...,"truncated":...}`. Add that tus metadata `role` must be one of `reference`, `encode`, `capture`, `other`, and `target` is one of the `upload_targets` of `/api/library` (`uploads`, `pq-references`, `pq-outputs`, `pq-inbox`).
13. Section 7.4: capture download is `GET /api/capture/download?path=<absolute path>` (not `name=`); delete is `DELETE /api/capture` with JSON `{"path": "<absolute path>"}`; library files are removed with `DELETE /api/library/file` and JSON `{"path": ...}`. Add this next to the capture example.
14. Section 8 drill table, column "Measured": fill with the numbers of section 5 of this log: probe pod replacement 3.8 s; source-controller leader 3.0 s; notification leader 8.2 s; NATS leader pod (3 members) stream usable 2.1 s, pod Ready 41 s; PostgreSQL primary pod delete with 2 instances 185 s to promotion (CNPG waits up to 180 s for a smart shutdown, then promotes; a node crash is different and was not measured), 198 s to healthy 2/2.
15. Section 11 (uninstall): (a) step 5 does not remove the namespaces `cnpg-system` and `keda` (created by `helm --create-namespace`; `kubectl delete -f deploy/namespaces.yaml` does not list them): add `kubectl delete ns cnpg-system keda`. (b) `helm uninstall cnpg` leaves 11 CRDs (`*.postgresql.cnpg.io`): add `kubectl delete crd $(kubectl get crd -o name | grep postgresql.cnpg.io)` after all Clusters are gone. (c) Delete the PVCs (`si-media`, `media-batch-data`, `media-inspector-cache`, `pq-service-results`, `report-service-files`, `nats-js-nats-*`, `si-pg-*`) while the storage provisioner is still running, otherwise a dynamic PV stays behind. (d) The charts create two ClusterRole/ClusterRoleBinding pairs (`source-controller-streaminsight-staging`, `streaminsight-ingest-health-service-nodes`); `helm uninstall` removed them (verified), no extra step. Verified timing of this order: LiveSource delete to no probe pods 5 s, 18 `helm uninstall` 29 s, Database/Cluster delete 5 s, namespace delete 49 s.
16. Section 6.1, step 2 and 6.4 table row 0: the default `SI_MEDIA_SIZE=500Gi` fails on a provisioner with limited free space; add "set `SI_MEDIA_SIZE` below the free space of the RWX backend".
17. Section 2.1 and 2.2: add the tested stack: Kubernetes v1.36.2+rke2r1, Helm v4.0.4 (works; guide reference says 4.3.1), kubectl 1.31 against a 1.36 server (works), canal CNI (NetworkPolicies enforced, no problem seen). Add the observed footprint on 2 workers: 59 pods, no CPU or memory pressure on 72-CPU nodes.
18. Section 13: replace the line "Multi-node has not been tested" by "Tested on 2 worker nodes of an RKE2 cluster, 2026-11-26 (`docs/install-guide-test-log.md`): see that log for what is and is not proven."

## 7. Defects in scripts and charts (proposed patches, not applied)

S1. `deploy/node-agent/templates/daemonset.yaml` line 62 hardcodes `appArmorProfile: { type: RuntimeDefault }`; kubelet on a host without AppArmor rejects the pod. Proposed: add `appArmorProfile: RuntimeDefault` to `values.yaml` and render
```yaml
{{- with .Values.appArmorProfile }}
            appArmorProfile: { type: {{ . }} }
{{- end }}
```
(allow `""` to omit it, `Unconfined` also accepted by the kubelet).

S2. `deploy/platform/install.sh`: (a) detect k3s with `kubectl -n kube-system get deploy traefik -o name` or an explicit `SKIP_TRAEFIK_CONFIG`/`INSTALL_GATEWAY` flag (default true) instead of the CRD test; (b) wrap rows "Gateway API CRDs check", "Traefik config", "Gateway streaminsight" and the `gatewayclass` wait in `if [[ "${INSTALL_GATEWAY:-true}" == true ]]`; (c) add `PG_INSTANCES`, `NATS_REPLICAS` and `STREAM_REPLICAS` to `site.env` and patch `cluster.yaml` (`spec.instances`, `spec.affinity`) and `streams.yaml` from them (this is D14 of the guide, now with a tested recipe).

S3. `deploy/si-release.sh` `pull-secret`: avoid `--docker-password=` on the command line. Proposed: build the config with `python3 -c` from `aws ecr get-login-password` and `... | kubectl create secret generic ecr-pull --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/dev/stdin --dry-run=client -o yaml | kubectl apply -f -`.

S4. Charts without scheduling knobs: add `nodeSelector: {}`, `tolerations: []`, `affinity: {}` to the 12 charts listed in Guide fix 7 and render them in every pod template (Deployments, CronJobs, ScaledJob job templates). For probes add `config.probeNodeSelector` and `config.probeTolerations` to source-controller and make the slot hostPath a value (`config.slotsHostPath`, default `/var/lib/streaminsight/thumbnail-slots`), because the template is baked into the image.

S5. `deploy/media-ingest/templates/upload-servers.yaml` line 118: emit `externalTrafficPolicy: Local` only when `serviceType` is `LoadBalancer` or `NodePort` (`helm template --set uploadServers.serviceType=ClusterIP --set uploadServers.ftp.enabled=true` renders it for ClusterIP, which the API server rejects). Also change `deploy/site/media-ingest.values.yaml` to ship the three servers disabled.

S6. `deploy/media-catalog/storage/si-media.yaml`: `chmod 0777 . captures ...` fails when the export root is not owned by uid 65534. Proposed: `chmod 0777 . 2>/dev/null || true; chmod 0777 captures ...`.

S7. `deploy/platform/cnpg/create-role-secrets.sh` creates 10 Secrets and `cluster.yaml` lists 10 roles, `db-init.sh` adds `ingest` and `report` later (12 Secrets at the end, as observed). Re-applying `cluster.yaml` after the services are installed would drop those two roles (not exercised). Proposed: list all 12 in both files.

S8. `deploy/probe-worker` `settings` and `pod-template.yaml`: see S4. Also the mounted path `/var/lib/streaminsight` is created by kubelet as `DirectoryOrCreate` in the DaemonSet; there is no check that the hostPath type is allowed by the node's SELinux context (Rocky had SELinux enforcing: no denial was observed).

## 8. Cluster-scoped objects (running list; all removed)

Created by us, with the file that created them:

| Kind / name | Created by |
|---|---|
| Namespaces `streaminsight-staging`, `streaminsight-ingest`, `streaminsight-data`, `cnpg-system`, `keda` | trial `namespaces.yaml` |
| Node labels `streaminsight.io/trial=true`, `streaminsight.io/probe=true` on worker01, worker02 | `kubectl label` |
| MutatingAdmissionPolicy and Binding `si-trial-pin-nodes` | trial `map-pin.yaml` (fixture) |
| PriorityClass `si-probe` | trial `priorityclasses.yaml` (copy of `deploy/platform/priorityclasses.yaml`) |
| CRDs `livesources.streaminsight.io`, `proberollouts.streaminsight.io` | `deploy/platform/crds/*` |
| ValidatingAdmissionPolicy and Binding `si-source-secrets-guard` | `deploy/platform/policies/si-source-secrets-guard.yaml` |
| StorageClass `local-path`, ClusterRole `si-trial-lpp-role`, ClusterRoleBinding `si-trial-lpp-bind` | trial `local-path.yaml` (fixture) |
| StorageClass `nfs`, ClusterRole and ClusterRoleBinding `si-trial-nfs` | trial `nfs-provisioner.yaml` (fixture) |
| CNPG chart 0.29.1: 11 CRDs `*.postgresql.cnpg.io`, APIService `v1.postgresql.cnpg.io`, ClusterRoles `cnpg-cloudnative-pg`, `-edit`, `-view`, ClusterRoleBinding `cnpg-cloudnative-pg`, Mutating and ValidatingWebhookConfiguration `cnpg-*` | `helm upgrade --install cnpg` |
| KEDA chart 2.21.0: 6 CRDs (`scaledjobs`, `scaledobjects`, `triggerauthentications`, `clustertriggerauthentications`, `cloudeventsources`, `clustercloudeventsources`), APIServices `v1beta1.external.metrics.k8s.io`, `v1alpha1.keda.sh`, `v1alpha1.eventing.keda.sh`, 4 ClusterRoles and 5 ClusterRoleBindings `keda-*`, ValidatingWebhookConfiguration `keda-admission` | `helm upgrade --install keda` |
| ClusterRole/Binding `source-controller-streaminsight-staging`, `streaminsight-ingest-health-service-nodes` | charts source-controller and health-service |
| 12 dynamic PVs (7 local-path, 5 nfs; PVCs of nats x3, si-pg x4, si-media, media-batch-data, media-inspector-cache, pq-service-results, report-service-files) | provisioners |
| Host directories on both workers `/opt/si-trial/local-path` and `/opt/si-trial/streaminsight/thumbnail-slots` (only these two existed under `/opt/si-trial`) | local-path helper pods, probe-worker DaemonSet |
| Host `198.51.100.59:/opt/si-trial` (charts, values, logs, baseline) | scp/tar |

Removed in this order: LiveSources, 18 releases (reverse order of guide section 11), leftover jobs/pods, PVCs (while provisioners ran), Database CRs, Secrets, Cluster `si-pg`, NATS, KEDA, CNPG, worker directories (a pod per worker mounting `/opt` and running `rm -rf /h/si-trial`, content listed first: only our two directories), provisioners and StorageClasses, VAP, CRDs, PriorityClass, the three namespaces, CNPG CRDs, `cnpg-system` and `keda` namespaces, the MAP and its binding, node labels, port-forward processes, `/opt/si-trial` on the host. Nothing was stuck in Terminating. No ImagePullSecret remains (they were in the namespaces; the ECR token itself was never written to a file).

## 9. Cleanup proof (baseline against after-state, same commands)

Command set identical to the baseline (`get ns,crd,clusterrole,clusterrolebinding,priorityclass,storageclass,csidriver,pv,validatingwebhookconfiguration,mutatingwebhookconfiguration,apiservice,validatingadmissionpolicy,validatingadmissionpolicybinding -o name`, MutatingAdmissionPolicy kinds, node labels and spec, `helm list -A`, `get pods -A` names and nodes, `get ds,deploy,sts -A`, namespace labels). Output of the comparison (also saved in the scratchpad as `cleanup-diff.txt`):

```text
### diff objects.txt              (identical)
### diff objects-extra-map.txt     (identical)   (pre-existing dns-ndots-config only)
### diff workloads.txt             (identical)
### diff pods.txt                  (identical)   (all 183 pods, same names, same nodes, including other teams' pods)
### diff helm-list (name, ns, revision, chart)  (identical)
### diff nodes-spec                (identical)   (taints, unschedulable, Ready, allocatable)
### diff nodes-labels              (identical)   (trial and probe labels removed)
### diff ns-labels                 (identical)
```
Also: no `kubectl port-forward` or helm/kubectl process left on the host; `/opt` on the host lists `containerd mpd rh si-c31` as before; no file outside `/opt/si-trial` was created on the host except the normal kubectl discovery cache under `~/.kube/cache`. During the whole run the pod list outside our namespaces never differed from the baseline (checked once mid-run and at the end). Normal churn: none visible.

## 10. What this test proves and what is still open

Proven on two real nodes (RKE2 1.36, Rocky 9.5, canal): the legacy-free install of 18 releases from ECR images with `si-release.sh`; CNPG with 2 instances and failover; NATS JetStream with 3 members and R3 streams surviving a leader-pod loss without message loss; KEDA jobs scheduled on a node other than the probe that wrote the file (RWX across nodes); probe pods created by the operator, receiving 20 Mb/s SRT from two sources, spread over both nodes; group capture, analysis and tus upload; leader hand-over times; clean uninstall back to the baseline.

Not proven: Gateway API routing (no controller; routes only created, never Accepted), hostname binding and 50 GiB upload timeouts; node sysctl `rmem_max` and `max-pods=250`; multicast probes and `if-media`; listener probes; real NFS CSI with `fsGroupPolicy: None`; AppArmor `Unconfined` on a host that has AppArmor (here AppArmor is off); loss of a whole node, drain, and relocation of probes; PostgreSQL failover after a node crash (only a pod delete, 185 s); notification delivery and destinations; XLSX import; SFTP/FTP/SMB servers; pg_dump and ECR refresh CronJobs; the UI in a browser (only static fetch and the API); `si-release.sh upgrade` and rollback; the guide's own `install.sh` real run (only `--dry-run`); persistence of two items the guide expects to see (`/api/interfaces` returned an empty list; the `status` field of `/v1/notifications/status` was not captured).

Caveats on reproducing: the trial used a pinning admission policy and two storage provisioners that a real site would replace by its own classes and node selection; the numbers in section 5 depend on 72-CPU nodes with free capacity.
