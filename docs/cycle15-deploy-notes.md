# Cycle 15 deploy notes (2026-11-09, deployer; routes OFF, shadow subject)

Built from commit 378807b (main) plus one uncommitted-at-build-time chart fix (see Defects, D-1; committed afterwards). Registry 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>, immutable tags.

## Preconditions (open items of docs/cycle15-implementation.md section 4)
- si-media sub-paths `captures` and `uploads` exist and are already mounted by legacy-core (`subPath` captures, uploads, pq). OK.
- KV bucket `SI_LEGACY_BRIDGE` has key `events` (also scte35, srt_metrics, alarms, pid_metrics, status, metrics). OK.
- source-controller (ns streaminsight-staging) runs with `SC_NAMESPACE=streaminsight-ingest`: it does not watch `si-c15-scratch`; no ClusterRole mentions livesources. OK (G18 confirmed: no pods created).
- CNPG CRD `managed.roles[]` has `connectionLimit` (db-init.sh does not set it; no limit applied).
- PostgreSQL max_connections 100, 30 in use before; peak during gates 43 (G13: 41). OK.
- NATS budget (JetStream max_file_store 3 GiB = 3072 MiB; reserved = sum of max_bytes): before 2960 MiB (EVENTS 768 + TELEMETRY 2048 + KV 16+64+64). Added NODE_STATE 16 MiB and scratch NODE_STATE_C15 16 MiB = 2992 MiB (80 MiB headroom). SOURCE_STATE_C15 is unbounded (counted 0). EVENTS used 111 MiB of 768 at start, 112 MiB at the end.
  EVENTS already carried `si.v1.health.>` (cycle 10); nothing changed there.
- Differs from the docs: none material. `00-preconditions.sh` cannot run before scratch.sh + the main releases exist (it asserts them), so it was run as G0 inside run-all.

## Platform changes made
- ECR: repositories `streaminsight/node-agent`, `streaminsight/health-service` created (IMMUTABLE, by deploy/kaniko/build.sh).
- NATS KV `NODE_STATE`: ttl 60 s, history 1, max value 262144, max bucket 16 MiB, file, 1 replica (`nats kv add` via nats-box).
- CNPG: role `health` appended to Cluster si-pg, Database CR `health` applied (status.applied true), Secrets streaminsight-data/health-db-credentials and streaminsight-ingest/health-service-db (key uri) by `deploy/health-service/db-init.sh`. (deploy/platform/cnpg/cluster.yaml still lacks `health`, like `notify`/`metrics`: main-session follow-up.)
- Scratch: namespace si-c15-scratch (PSA baseline), KV NODE_STATE_C15 (16 MiB) and SOURCE_STATE_C15, schema hs15scratch in database `health`, driver pod si15-drv, si15-stubs, release health-service-c15 (helm rev 5 after the gates). LEFT IN PLACE: 99-cleanup.sh deletes the namespace (needs approval), and run-all.sh was killed before its last step for that reason.
- Not touched: legacy-core, the 13 LiveSources, other releases, routes, notification channels (0 enabled; nothing sent anywhere), production 192.0.2.159.

## Images
| Service | Tag | Digest |
|---|---|---|
| node-agent 1.0.0 | 1.0.0-378807b | sha256:0cc875c404dc5d9323cb57ce4100c1a6903cce0f9fccca8d495494653b61b4f8 |
| health-service 1.0.0 | 1.0.0-378807b | sha256:54f099fbee5ecbd1c2b02f62a356b1c13e0a273e5b0f89db145168ede5310c60 |
| ts-analysis 1.2.0 | 1.2.0-378807b | sha256:7a1e21db0f8be2328f51b7266b97026f6bde7bfaab36e98670ac43af0a4ff96a |
Built with Kaniko Jobs in streaminsight-build; success decided by Job status plus the ECR digest. (The "failed to create fsnotify watcher: too many open files" line at the end of the log is the known harmless stream message.)
The first health-service build FAILED: see D-2.

## Releases (namespace streaminsight-ingest unless noted)
- `node-agent` helm rev 2 (rev 1 = install; rev 2 = G12's rollout annotation, same image 1.0.0-378807b): `helm upgrade --install node-agent deploy/node-agent -n streaminsight-ingest --set image.repository=<reg>/node-agent --set image.tag=1.0.0-378807b`. DaemonSet 1/1, hostNetwork, port 9479. Publishes NODE_STATE/tsanalyzer every 5 s (bond0 present, no veth).
- `health-service` rev 1: `helm upgrade --install health-service deploy/health-service -n streaminsight-ingest --set image.repository=<reg>/health-service --set image.tag=1.0.0-378807b`. Event subject = shadow (`si.v1.health.shadow.event`), routes OFF (no HTTPRoute health-service / health-service-db), HPA 2..4 (now 3 replicas: CPU 61 % of the 100m request, see open items). Leader elected, epoch 1.
- `ts-analysis` rev 25 -> 26: `helm upgrade ts-analysis deploy/ts-analysis -n streaminsight-ingest --reset-then-reuse-values --set image.tag=1.2.0-378807b`. `--dry-run=server` diff against the live manifest was exactly the two image lines. api 2/2 rolled. The chart's appVersion still prints 1.1.1 (chart not touched). `POST /v1/admin/purge` refuses a wrong confirmation and scope stream with 400 (nothing deleted).
- Scratch: `health-service-c15` (si-c15-scratch), driven by tests/cycle15/scratch.sh.

## Defects found (none fixed in service code)
- D-1 (chart, fixed here): `HS_RMEM_MIN` rendered as `1.34217728e+08` (Helm float64 + `quote`), so the migrate hook and the pods crashed with `ValueError`. Fix: `| int64 | quote` in deploy/health-service/templates/_helpers.tpl. Chart tests (test_helm.py) did not catch it.
- D-2 (packaging, for the coder): `services/health-service/Dockerfile` has `COPY api ./api` and `prepare-context.sh` copies `services/health-service/api`, which does not exist in git (empty dir never committed): the first Kaniko build failed ("lstat /workspace/api"). Workaround without touching repo files: an empty `api/` directory in the generated build-context (gitignored). Fix: add the directory with the contract file, or drop the COPY.
- D-3 (packaging): `tools/` is not copied into the health-service image, so the 6 vendoring-identity tests in `tests/test_vendored.py` (and G1's in-image unit run) error with FileNotFoundError `/opt/health-service/tools/vendor_health.py`. Runtime unaffected.
- D-4 (service): Lease is NOT released on SIGTERM. Pod exits in about 2 s (log: `signal.received`, `shutdown.done seconds 0.006`, no release/flush line) but the Lease keeps the old holder with frozen renewTime; the standby takes over only when it expires: 10 to 17 s (design: 5 s). Evidence: three G11 runs (14, 16, 17 s) and two manual deletes of the scratch leader; RBAC has get/update on the Lease. `Elector.release()` swallows `KubeError` silently (leader.py:93): probably the failing path.
- D-5 (chart/service): rolling update drops a few requests (G16: 1 of 720 on helm upgrade, 4 of 600 on rollout restart and 4 of 600 on rollback: URLError / ConnectionReset). The process exits within milliseconds of SIGTERM and the chart has no preStop delay or lame-duck period, so endpoints still send traffic to a stopping pod.
- D-6 (parity, design decision to confirm): `/api/status` of health-service drops `rcvbuf_bytes` from every stream (selection.INTERNAL_KEYS, documented in the design); legacy-core includes it and the UI (app.js:769) uses it for the "Receive buffer" row: after the route flip it would show "n/a". 13 of 13 items differ over 718 samples (G6: 9,334).
- D-7 (harness, tests/cycle15, for the tester/coder): G6 and G18 build LiveSource stubs that the CRD rejects (missing required spec.interface, expectedBitrateBps, captureSeconds, limits, link; `displayName: off/on` parsed as YAML boolean), so the disabled/restarting/order checks fail and the "2,000 CR stubs" part of G18 created 0 CRs (its two PASS lines are vacuous). G15's "raw bytes kept" check has a quoting bug (SQL `""`); verified by hand: 4 rows, error text present, raw 9..1047 bytes. G3 "bond0 rx rate within 2 %" compares byte deltas of unaligned windows; the same comparison done by rate over 60 s differs by 6e-6 (pass). G8 "every clean is audited" listed 7 of 8 rows because the concurrent clean (30 s) was still unfinished when listed; all 8 cleans have rows (validation 400s are not audited).
- D-8 (open): G14 PostgreSQL blackhole (NetworkPolicy egress deny) did not make the service answer degraded/503 (twice, reproducible). Unverified cause: established pooled connections survive a NetworkPolicy (conntrack), so the harness may not interrupt them. The unit/pool tests cover the 503 path.
- Environment: AppArmor on this node denies `signal.raise_signal(SIGTERM)` in the node-agent test (1 of 27 in-image tests errors with PermissionError) and `kill` from `kubectl exec`; real SIGTERM from the kubelet works (D-4 log).

## Rollback
- `helm rollback ts-analysis 25 -n streaminsight-ingest` (back to 1.1.1-33b9201).
- `helm uninstall health-service -n streaminsight-ingest`; `helm uninstall node-agent -n streaminsight-ingest`. The NODE_STATE bucket, the `health` role/database and the Secrets stay (deletion needs approval).
- Scratch: `helm uninstall health-service-c15 -n si-c15-scratch`; namespace, buckets NODE_STATE_C15 / SOURCE_STATE_C15 and schema hs15scratch deletion needs approval.
