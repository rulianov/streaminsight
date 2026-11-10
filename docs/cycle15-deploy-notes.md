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

# Round 2 (2026-11-09, deployer): health-service 1.0.1, ts-analysis appVersion 1.2.0

Built from commit 6cb7613 (clean tree; the only later edits are the two gate-script fixes listed below).

## Image
| Service | Tag | Digest |
|---|---|---|
| health-service 1.0.1 | 1.0.1-6cb7613 | sha256:e82546b95baab4cc8ad857e6c156375ec2123178c66ceba4ce6e6d281691e268 |
`prepare-context.sh` + `deploy/kaniko/build.sh` (Job kaniko-health-service-1-0-1-6cb7613-105523, Complete 1/1, 73 s; digest confirmed with `aws ecr describe-images`). D-2 (api dir) and D-3 (tools/) are fixed: the build needed no workaround and the in-image unit run (G1) passes.

## Releases
- `health-service-c15` (si-c15-scratch): `tests/cycle15/scratch.sh` with the new image (rev 6), G16 added rev 7 (annotation) and rev 8 (rollback): now rev 8, chart 0.1.1, image 1.0.1-6cb7613.
- `health-service` (streaminsight-ingest): rev 1 -> **rev 2**: `helm upgrade health-service deploy/health-service -n streaminsight-ingest --reset-then-reuse-values --set image.tag=1.0.1-6cb7613 --wait`. 3/3 ready, no restarts. HS_EVENT_SUBJECT=shadow, routes OFF (no HTTPRoute), HS_HTTP_GRACE_S 6, HS_HTTP_INFLIGHT_S 10, HPA 2..4 (3 replicas, 64 % of the 70 % target).
- `ts-analysis` rev 26 -> **rev 27**: `helm upgrade ts-analysis deploy/ts-analysis -n streaminsight-ingest --reset-then-reuse-values --wait`. Image stays 1.2.0-378807b. A `--dry-run=server` diff against the live manifest showed only `app.kubernetes.io/version` labels and `TA_VERSION` 1.1.1 -> 1.2.0 (so /health version strings are now correct). api 2/2 rolled once, `/healthz` ok. The migrate hook ran (idempotent).
- `node-agent`: unchanged (helm rev 3, a G12 rollout annotation; same image 1.0.0-378807b).

## Harness fixes made here (tests/cycle15, not service code)
- 14-g14-dependencies.sh: the PostgreSQL/NATS "blackhole" NetworkPolicies were VACUOUS. Kubernetes NetworkPolicies are additive and the chart's own egress policy (`health-service-c15`) already allows 5432 and 4222, so a narrower second policy never cut anything (verified by hand: connect to si-pg-rw:5432 still worked with the block policy applied). That is the true cause of D-8 (not conntrack alone). The gate now saves and deletes the chart policy for the outage and restores it afterwards (also in an EXIT trap).
- 18-g18-resources.sh: `g18-top.log` was appended across runs, so peaks could come from an older run; it is truncated at the start now.
Both are uncommitted-by-others edits of the gate harness; the tester should review.

## D-6 confirmed on the main release
`/api/status` of the main health-service (1.0.1) vs legacy-core, 3 reads 5 s apart (in-cluster, via the scratch driver): 13 items each, `rcvbuf_bytes` present on 13 of 13, value equal on 13 of 13, per-item key sets equal 13 of 13. Values: 268435456 (256 MiB, the granted SO_RCVBUF) or null on both sides (null for the same items on both).

## Rollback
- `helm rollback health-service 1 -n streaminsight-ingest` (back to 1.0.0-378807b, which lacks the Lease release fix and drops rcvbuf_bytes).
- `helm rollback ts-analysis 26 -n streaminsight-ingest` (same image; only the version labels differ), or 25 for 1.1.1-33b9201.
- Scratch: `helm rollback health-service-c15 5 -n si-c15-scratch`.

## Side effects, open items
- Rolling restarts of the real health-service (3 pods) and ts-analysis-api (2 pods) once each. Synthetic events only on `si.v1.health.c15.shadow.event`; nothing on `si.v1.health.event`, no notification traffic.
- G14 temporarily removed and restored the scratch chart NetworkPolicy; G18 created and deleted 2,000 LiveSource stubs in si-c15-scratch only; the 13 real LiveSources are untouched (13 present).
- si-c15-scratch left in place (namespace, KV NODE_STATE_C15 / SOURCE_STATE_C15, schema hs15scratch): deletion needs approval.
- Pre-existing, not from this cycle: failed `cycle12-shadow-*` Job pods (Error) in streaminsight-ingest.
- G5 is not re-runnable on a scratch release that already ran it (see test results); the first-run result (12 pass) stands.
- Not run (need approval): G4, G9, 10b-switch-real.sh, G17. G10/G19 need NT_IMAGE.

# Round 3 (2026-11-09 night, tester/deployer)

- Approved by the user and done: scratch deleted with `99-cleanup.sh` after inspecting each target. Targets inspected first: namespace si-c15-scratch (pods health-service-c15 x2, si15-drv, si15-stubs, 8 helm secrets; no PVC), NATS KV NODE_STATE_C15 and SOURCE_STATE_C15 (the only c15 buckets, both empty), PostgreSQL schema `hs15scratch` in database `health` (`c15notify` did not exist). Verified gone afterwards (namespace, KV list, schema). Nothing named c10 touched (si-c10-scratch, SOURCE_STATE_C10, SI_LEGACY_BRIDGE_C10 still present). The 13 LiveSource CRs and the main releases are untouched.
- Fresh scratch: `HS_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/health-service:1.0.1-6cb7613 tests/cycle15/scratch.sh` (helm rev 1 of health-service-c15 in si-c15-scratch, chart 0.1.1). Also installed for G10/G19 only: `notification-service-c15` (same image as the live notifier, 1.0.3-5527ae3, scratch values: own schema c15notify, test mode redirect to `mock-webhook` in si-c15-scratch, no internet egress, scratch channels only) and the mock webhook pod. Neither can reach Telegram/Slack/webhooks; the real notifier was only read (`GET /api/notifications`), 0 channels throughout.
- Main release unchanged: health-service helm rev 2 (1.0.1-6cb7613, shadow subject, routes OFF), node-agent, ts-analysis rev 27, legacy-bridge-events rev 1 (running, release in streaminsight-ingest).
- G4 side effects: a hostNetwork pod `si15-udp` (deleted) raised the node's RcvbufErrors by 9997 on 127.0.0.1 only; legacy-core logged its own KERNEL_UDP_DROPS (visible in its /api/health events), published on `si.v1.health.event` by the bridge; nothing was delivered anywhere. After the burst: 13 of 13 sources `running`, no restarts of legacy-core, probes or bridges.
- Event switch (10b) and routes (G17): NOT performed. Nothing changed in `event_subject` (shadow), the bridge (replicaCount 1) or the routes (none); ts-analysis `dbRoute` unchanged.
- Left in place (for the next run): the fresh scratch (namespace, buckets, schema hs15scratch, scratch notifier, mock). `99-cleanup.sh` removes it (does not delete the notifier schema c15notify separately: it drops it and the namespace); needs approval again.

## When 10b / G17 can run
After 2026-11-10 15:54 UTC (24 h of shadow; 2026-11-11 about 20:25 UTC for 24 h on 1.0.1): `HOURS=24 tests/cycle15/09-g9-shadow-parity.sh` must pass with real events on both sides (a quiet day gives a vacuous result: say so, or accept it explicitly), then the user's go-ahead for the switch: `SWITCH_APPROVED=yes tests/cycle15/10b-switch-real.sh switch` and later `ROUTES_APPROVED=yes GATEWAY_URL=<staging gateway> HS_IMAGE=... tests/cycle15/17-g17-routes.sh`.
Rollback if 10b is run: `SWITCH_APPROVED=yes tests/cycle15/10b-switch-real.sh rollback` (subject shadow, bridge cursor purge, bridge back to 1, replay check). Routes: `helm upgrade health-service ... --set route.enabled=false --set dbRoute.enabled=false` and `helm upgrade ts-analysis ... --set dbRoute.enabled=true`.
