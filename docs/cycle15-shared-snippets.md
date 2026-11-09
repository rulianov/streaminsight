# Cycle 15: proposed edits to shared files (main session applies; nothing here is applied)

Design: `docs/cycle15-health-service.md`. Apply serially in the main session, in the deploy queue order, before the cycle 15 deploy.

## 1. `deploy/platform/nats/streams.yaml` (append after the cycle 13 `SOURCE_STATE` block)

```sh
              # Cycle 15: latest node sample per node (node-agent -> health-service). Keys <nodekey> and <nodekey>.pods.
              if nats $S kv info NODE_STATE >/dev/null 2>&1; then echo "NODE_STATE exists"; else
                nats $S kv add NODE_STATE --history 1 --ttl 60s --storage file --replicas 1 \
                  --max-bucket-size 16MiB --max-value-size 262144
              fi
              nats $S stream info KV_NODE_STATE >/dev/null
```

- JetStream reservation check (G0): TELEMETRY 2 GiB + EVENTS 768 MiB + KV (`SI_LEGACY_BRIDGE` 16 MiB, `SOURCE_STATE` 64 MiB,
  `SOURCE_STATE_SHADOW` 64 MiB, `NODE_STATE` 16 MiB) = about 2.93 GiB of the 3 GiB `maxSize`. If EVENTS was raised (cycle 10 Q9), raise `maxSize`
  in `deploy/platform/nats/values.yaml` first.
- EVENTS already carries `si.v1.health.>` (cycle 10); no stream edit.

## 2. NATS permissions (only if per-user permissions are enabled; the chart has none today)

- node-agent user: publish `$KV.NODE_STATE.>`, `$JS.API.STREAM.INFO.KV_NODE_STATE`, `_INBOX.>`. Nothing else.
- health-service user: KV watch/get `NODE_STATE`, `SOURCE_STATE`, get `SI_LEGACY_BRIDGE.status`; publish `si.v1.health.event`,
  `si.v1.health.shadow.event`; `_INBOX.>`.
- legacy-bridge user: unchanged (it keeps `si.v1.health.event` until the bridge-events release is uninstalled).

## 3. `deploy/platform/cnpg/cluster.yaml` (managed roles)

```yaml
      - name: health             # cycle 15; password Secret created by deploy/health-service/db-init.sh
        ensure: present
        login: true
        connectionLimit: 25      # server-side backstop (CNPG RoleConfiguration field; check it in the installed CRD [unverified]); 4 pods x 5 + rollout surge + migrate Job
        passwordSecret:
          name: health-service-db-role
```

Also add the missing `metrics` and `notify` role comments noted in cycle 10 if not done yet. Connection budget after cycle 15 (steady):
about 24-29 (measured in cycle 10) + 10 (health-service) = under 40 of `max_connections=100`.

## 4. `deploy/platform/policies/` (new, optional)

A ValidatingAdmissionPolicy that pins the node-agent pod shape in `streaminsight-ingest` (label `app.kubernetes.io/name=node-agent`):
`hostNetwork: true`, `hostPID/hostIPC` false, hostPath volumes only `/sys/fs/cgroup` and the paths in the policy parameter, every hostPath
`readOnly`, `runAsNonRoot`, `capabilities.drop: [ALL]`, no `add`, `automountServiceAccountToken: false`. Reason: the namespace is PSA privileged,
so nothing else stops a later chart edit from widening the agent.

## 5. `deploy/README.md` (new section 5.x "Cycle 15: node-agent and health-service")

Contents to add when the cycle is deployed: build commands (`services/node-agent/prepare-context.sh`, `services/health-service/prepare-context.sh`,
`deploy/kaniko/build.sh ...`), `aws ecr create-repository --repository-name streaminsight/node-agent` and `streaminsight/health-service`
(immutable tags), `DB=health ROLE=health APP_SECRET=health-service-db deploy/health-service/db-init.sh`, install order (node-agent, then
health-service with `eventSubject=shadow` and both routes off, ts-analysis 1.2.0), the event switch and its rollback (design section 12 step 5,
including the bridge cursor reset before scaling the bridge back up), the route takeover order for `/api/database` (enable `health-service-db`
first, then `ts-analysis dbRoute.enabled=false`), `nodeAgent.nodeDisks` defaults per platform (k3s `/var/lib/rancher/k3s/storage`, empty on managed
clouds), host port 9479, `--set appArmor...` not needed (RuntimeDefault).

## 6. `docs/migration-plan.md`

- Section 4.2 row 14: "Consumes" add KV `NODE_STATE`, `LiveSource` status; "Publishes" add `si.v1.health.shadow.event` (shadow phase only).
- Section 10.5 table: add `node-agent (DaemonSet; hostNetwork + read-only hostPath; no child signals) | no | streaminsight-ingest (PSA
  privileged for host access; AppArmor RuntimeDefault)` and change the health row: `health-service API | no | streaminsight-ingest (mounts
  si-media read-only; restricted-compatible pod)`.
- Cycle 15 entry: replace "read-only hostPath for `/proc/net/snmp`, `/sys/class/net`" with "hostNetwork for the node's network counters and
  read-only hostPath only for `/sys/fs/cgroup` and node disk directories"; add "status: DESIGNED (2026-11-09), design
  `docs/cycle15-health-service.md`"; add the dependency on ts-analysis 1.2.0 and that `legacy-bridge-status` stays until cycle 16.
- Cycle 16: add "uninstall `legacy-bridge-events` (if not already) and `legacy-bridge-status`; remove `legacy-core` from health-service
  `config.owners`; uninstall the ts-analysis `dbRoute` facade".
- Appendix A: unchanged (health-service already owns the four paths).

## 7. Additions after implementation (2026-11-09, coder; see `docs/cycle15-implementation.md`)

- **`deploy/README.md` 5.x, exact commands** (replace the sketch in section 5 above):
  ```
  aws ecr create-repository --repository-name streaminsight/node-agent --image-tag-mutability IMMUTABLE --region us-east-1
  aws ecr create-repository --repository-name streaminsight/health-service --image-tag-mutability IMMUTABLE --region us-east-1
  services/node-agent/prepare-context.sh && deploy/kaniko/build.sh node-agent build-context/node-agent 1.0.0-<sha7>
  services/health-service/prepare-context.sh && deploy/kaniko/build.sh health-service build-context/health-service 1.0.0-<sha7>
  services/ts-analysis/prepare-context.sh && deploy/kaniko/build.sh ts-analysis build-context/ts-analysis 1.2.0-<sha7>
  deploy/health-service/db-init.sh                                    # database + role `health`, Secret health-service-db in streaminsight-ingest (DRY_RUN=1 first)
  helm upgrade --install node-agent deploy/node-agent -n streaminsight-ingest --set image.repository=... --set image.tag=1.0.0-<sha7>
  helm upgrade --install health-service deploy/health-service -n streaminsight-ingest --set image.repository=... --set image.tag=1.0.0-<sha7>     # shadow subject, routes OFF
  helm upgrade ts-analysis deploy/ts-analysis -n streaminsight-ingest --reuse-values --set image.tag=1.2.0-<sha7>                                   # no route change
  ```
  `nodeAgent.nodeDisks` defaults per platform (k3s `/var/lib/rancher/k3s/storage`; `--set-json nodeDisks=[]` on EKS / GKE / AKS / OKE), host port 9479 (`config.httpPort`).
- **Client label**: pods that must reach health-service (the cluster tests' driver `si15-drv`, Prometheus) carry `streaminsight.io/health-client=true`; the health-service NetworkPolicy
  admits only those, the gateway namespace (`kube-system`, traefik) and the node address. Add the label to the monitoring pods or set `networkPolicy.enabled=false`.
- **PriorityClass**: node-agent uses the existing `si-probe` (`deploy/platform/priorityclasses.yaml`); nothing to add.
- **Namespace policy**: `streaminsight-ingest` stays PSA privileged (hostNetwork + hostPath of node-agent). Optionally the ValidatingAdmissionPolicy of section 4 pins the node-agent pod
  shape; the chart already refuses to render a wider hostPath (`na.validate`), the policy protects against a later hand edit.
- **`docs/migration-plan.md`**: Cycle 15 entry status becomes "IMPLEMENTED LOCALLY (2026-11-09), not deployed"; add the deviations D1 (base image), D2 (LIST instead of watch), D6 (SQLite AVG
  summation) and the new test directory `tests/cycle15/`.
- **`CLAUDE.md`**: the placeholders `Stack: <language/framework>`, `Run locally`, `Tests` can now be filled for the services of cycles 10-15: Python 3.12, `stdlib ThreadingHTTPServer` +
  psycopg 3 / nats-py; local tests `tests/cycle15/run-local.sh` (and the `run-local.sh` of cycles 9, 10, 13).

## 8. NATS and platform, unchanged from section 1-3

KV `NODE_STATE` (history 1, TTL 60 s, max value 262144, max bucket 16 MiB) is the ONLY platform object the charts need; `G0` (`00-preconditions.sh`) asserts its settings, the JetStream reservation
total against the account limit and that EVENTS carries `si.v1.health.>`.

## 9. Order of the deploy queue (for the main session)

1. Platform: KV `NODE_STATE`, CNPG role (db-init.sh does the role and database itself, like cycle 10), label on the monitoring pods. 2. Images. 3. `node-agent`. 4. `health-service`
(shadow, routes off) and ts-analysis 1.2.0. 5. Scratch gates (`run-all.sh`), then the 24 h shadow window and G9. 6. With the user's go-ahead: event switch (`10b-switch-real.sh`), then routes
(`17-g17-routes.sh`). Cycle 16 removes the legacy owner and the bridges.
