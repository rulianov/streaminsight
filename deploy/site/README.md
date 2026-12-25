# Site values

Everything in this repository that is specific to the reference cluster (k3s, one node `tsanalyzer`, `192.0.2.105`) and must be
reviewed before installing on another cluster. The same table, with context, is at the top of `docs/install-guide-k8s.md` section 3.6.

The files here hold placeholders. Do not edit them in place: `cp -r deploy/site site` (ignored by git), edit every line marked `SITE`, and
`deploy/si-release.sh` uses `./site` automatically (`SITE_DIR=<dir>` for another folder). `install` refuses files that still contain `192.0.2.x` addresses.

Two substitution points:

1. **Platform script** `deploy/platform/site.env` (read by `deploy/platform/install.sh`, override from the environment): Gateway
   hostname, class and port, the fast RWO and the RWX StorageClass names, optional NFS provisioning (server, share), optional backups.
2. **Helm values files in this directory**, passed with `-f`: `notification-service.values.yaml`, `health-service.values.yaml`,
   `media-ingest.values.yaml`, `node-agent.values.yaml` (timezone, API server / node / pod / service CIDRs, node disk paths). Add `imagePullSecrets` in the same
   files for a private registry.

| What | Reference value | Where it is set | How to change |
|---|---|---|---|
| Gateway hostname | `streaminsight.example.org` | `deploy/platform/gateway/gateway.yaml` (listener `hostname`) | `GATEWAY_HOSTNAME` in `site.env`. Required in practice: the legacy-core route is `PathPrefix /` and answers any host the listener accepts |
| GatewayClass | `traefik` | `gateway.yaml` `gatewayClassName` | `GATEWAY_CLASS` |
| Listener port | `8000` (Traefik `web` entrypoint, container port; Service port 80) | `gateway.yaml`, `gateway/traefik-config.yaml` (k3s) | `GATEWAY_PORT` (must equal the controller's HTTP entrypoint port) |
| Traefik settings (k3s) | Gateway API provider on, read/write timeouts 0 | `deploy/platform/gateway/traefik-config.yaml` | k3s only; applied automatically when the `HelmChartConfig` CRD exists. Other controllers: equivalent settings by hand |
| Fast RWO class | `local-path` | `cnpg/cluster.yaml` (`storage`, `walStorage`), `nats/values.yaml`, `legacy-core` `persistence.storageClassName` | `FAST_STORAGE_CLASS` patches cluster.yaml and NATS in `install.sh`; legacy-core: `--set persistence.storageClassName=...` |
| RWX class | `nfs` | `pq-service` `results.storageClassName`, `media-batch` / `media-inspector` `data.storageClassName`, `deploy/media-catalog/storage/si-media.yaml`, `cnpg/backup/pgdump-cronjobs.yaml.tmpl` | `RWX_STORAGE_CLASS`; charts: `--set results.storageClassName=...` / `--set data.storageClassName=...`; si-media: guide 5.6 |
| NFS server and share | `192.0.2.38`, `/tsanalyzer` | `deploy/platform/storage/nfs-storageclass.yaml.tmpl` (rendered) | `NFS_SERVER`, `NFS_SHARE` with `INSTALL_NFS_STORAGECLASS=true` |
| API server and node addresses | `192.0.2.105/32` | `networkPolicy.apiServerCidrs` (notification-service, health-service), `networkPolicy.nodeCidrs` (health-service) | the `*.values.yaml` files here |
| Pod and service CIDR | `10.42.0.0/16`, `10.43.0.0/16` | `networkPolicy.exceptCidrs` (notification-service) | `notification-service.values.yaml` |
| Gateway controller namespace | `kube-system` | `networkPolicy.gatewayNamespace` (health-service) | `health-service.values.yaml` |
| Timezone | `America/New_York` | `config.serverTimezone` (notification-service, health-service); legacy-core uses the node zone | the `*.values.yaml` files; runtime-selectable afterwards (guide 6.2) |
| Node disk directories | `/var/lib/rancher/k3s/storage` | `nodeDisks` (node-agent) | `node-agent.values.yaml`; managed clusters `nodeDisks: []` |
| Image registry | `docker.io/rulianov/streaminsight-<service>` (public) | `SI_REGISTRY` of `si-release.sh`; `BASE_IMAGE` build arg; `deploy/kaniko/*` (builds push to AWS ECR) | guide section 4 |
| Image pull credentials | none in charts | `imagePullSecrets` (default `[]`) of every chart | guide 4.3 |
| AppArmor Unconfined | on (k3s, Ubuntu 26.04) | `APPARMOR_UNCONFINED` in `versions.env`, chart values `appArmorUnconfined` | guide 2.6 and 11 |
| Node labels | `streaminsight.io/multicast`, `if-media=bond0` | nodes | guide 2.4 |
| Role passwords | generated | Secrets `<role>-db-credentials` | `deploy/platform/cnpg/create-role-secrets.sh` (never in git) |
