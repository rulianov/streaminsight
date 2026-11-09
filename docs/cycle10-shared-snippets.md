# Cycle 10: proposed edits to shared files (main session applies; nothing here is applied)

Design: `docs/cycle10-notification-service.md`. Apply serially in the main session, after cycle 13's cluster test (deploy queue order).

## 1. `deploy/platform/nats/streams.yaml` (append after the cycle 13 `SOURCE_STATE` block)

```sh
              # Cycle 10: health events (legacy-bridge-events now, node-agent/health-service in cycle 15). Idempotent.
              if ! nats $S stream info EVENTS -j | grep -q 'si.v1.health.'; then
                nats $S stream edit EVENTS --subjects "si.v1.scte35.>,si.v1.analysis.>,si.v1.alarm.>,si.v1.health.>" --force
              fi
              nats $S stream info EVENTS -j | grep -q 'si.v1.health.'
```

- `SI_LEGACY_BRIDGE` and `SOURCE_STATE` already exist. The new bridge keys (`status` in `SI_LEGACY_BRIDGE`, legacy entries in `SOURCE_STATE`) need
  no bucket change.
- **Only if gate G0 shows < 40 % EVENTS headroom and the user agrees (Q9)**: add `--max-bytes 1GiB` to the edit above.
  JetStream total would then be 2 GiB + 1 GiB + KV ≈ 3.1 GiB, which **exceeds** `maxSize: 3Gi`. Raise `maxSize` to 4Gi in
  `deploy/platform/nats/values.yaml` first. Root disk: 87 GB free (cycle 9).

## 2. NATS permissions `deploy/platform/nats/` (if per-user permissions are in force)

- **notification-service user**:
  - subscribe and JetStream API for ordered consumers on `EVENTS` with filters `si.v1.alarm.recorded` and `si.v1.health.event`
    (`$JS.API.STREAM.INFO.EVENTS`, `$JS.API.CONSUMER.CREATE.EVENTS.>`, `$JS.API.CONSUMER.DELETE.EVENTS.>`);
  - KV watch of `SOURCE_STATE` (same list as the operator user in `docs/cycle13-shared-snippets.md` section 4);
  - KV get of `SI_LEGACY_BRIDGE` key `status` (`$JS.API.DIRECT.GET.KV_SI_LEGACY_BRIDGE.>` or `$KV.SI_LEGACY_BRIDGE.status`);
  - `_INBOX.>`;
  - **no publish rights** except on JetStream API subjects.
- **legacy-bridge user** (shared by all bridge releases), additions:
  - publish `si.v1.health.event`;
  - put `$KV.SOURCE_STATE.>`. NATS cannot restrict this to legacy keys; the bridge code skips `record=probe` CRs.

## 3. `deploy/platform/cnpg/cluster.yaml` (managed roles, after `metrics`)

```yaml
      - name: notify             # cycle 10; password Secret created by deploy/notification-service/db-init.sh
        ensure: present
        login: true
        passwordSecret:
          name: notify-db-credentials
```

Database `notify`, owner `notify`, created by `deploy/notification-service/db-init.sh`, following the pattern of the other services. Plan 6.1
already lists `notify`.

## 4. `deploy/alarm-service/values.yaml`

```yaml
  publishRecorded: true       # cycle 10: notification-service consumes si.v1.alarm.recorded
```

Applied with `helm upgrade alarm-service ... --reset-then-reuse-values`. No image change: 1.0.0 implements it (`config.py:71`, `store.py:91`).

## 5. `docs/migration-plan.md`

### 5.1 Section 4.2, row 8 (replace)

```
| 8 | **notification-service** | Rules, channels, digests, input-down watch, test send, heartbeat | `notify.*` (settings without secrets, engine state, outbox/deliveries) + Secret `si-notify-webhooks` (get/update/patch by resourceName only) | `/v1/notifications*`; legacy `/api/notifications`, `/api/notifications/test` | – | `alarm.recorded`, `health.event`, KV `SOURCE_STATE` (probe entries for `record=probe`, bridge-fed legacy entries otherwise), `LiveSource` (read) | none: fixed 1 active (Lease + PG epoch) + 1 standby; both serve the API | leader-elected |
```

### 5.2 Section 4.3, communication table

Replace the "alarm -> notification" row:

```
| alarm -> notification | async | JetStream ordered consumer on `si.v1.alarm.recorded`, cursor stored in PostgreSQL with the state (effectively-once); transactional outbox to webhooks, at-least-once only for a send in flight at a hard kill | replaces in-process `Store.listeners` (`store.py:236`) |
```

Add these rows:

```
| health (legacy-bridge-events; node-agent from cycle 15) -> notification | async | ordered consumer on `si.v1.health.event` | replaces `Store.event` listener |
| legacy-core `/api/status` -> legacy-bridge-status -> KV `SOURCE_STATE` -> notification, source-controller, health | async (KV, 2 s) | latest value per CR name; skipped for `record=probe` | legacy-only, removed at cycle 16 |
```

### 5.3 Cycle 10 entry (replace the Scope and Acceptance lines, add a status line)

```
**Status: DESIGNED (2026-11-06).** Design `docs/cycle10-notification-service.md`. Decisions: vendored `render`/`normalise` (AST identity) +
ported engine with all state persisted per tick in database/role `notify`; Lease `notification-service` + PostgreSQL fencing epoch; inputs
`si.v1.alarm.recorded` (alarm-service `publishRecorded=true`), `si.v1.health.event` (new release `legacy-bridge-events`, legacy-bridge 1.3.0),
KV `SOURCE_STATE` chosen per source by the `record` annotation (legacy entries from new release `legacy-bridge-status`, polling legacy
`/api/status` every 2 s); outbox with parity retries (3 attempts) and a dead letter; webhooks in Secret `si-notify-webhooks`; route OFF until the
gates pass. Production today: notifications enabled, 1 Telegram channel, 1 rule (P1 + input state + health, 15 min digest). Depends on
cycle 9 (bridge code base) and cycle 13 (`record` semantics, probe KV fields; gate G5). Open: Q1-Q10 in the design.
- **Scope**: `notify.py`; input-down watch on KV `SOURCE_STATE` (legacy entries fed by legacy-bridge-status until a source is `record=probe`);
  health events via legacy-bridge-events until cycle 15; webhooks in a Secret; Lease leader + epoch fencing; digests and all engine state persisted.
- **Acceptance**: G1 ported `tests/test_notifications.py` (9 tests) passes; G2 offline replay vs the monolith `Notifier` identical; G3 mock-webhook
  bodies byte-equal to `render` output; G6 leader kill gives 0 duplicates and 0 losses across 50 alarms (5 runs, plus rollout and rollback);
  G7 digest and input state survive a kill; tests never reach a real webhook (redirect + fake secrets + egress NetworkPolicy).
```

### 5.4 Reserved bridge subjects (`docs/cycle7-bridge-alarms.md` section 6 table; a done cycle's doc, edit by the main session)

- Row `events` (health): cycle 15 -> **10** (release `legacy-bridge-events`, no sync/anti-entropy).
- Row `/api/status`: "KV `SOURCE_STATE`, HTTP poll every 2 s, cycle 10" stays. Add "(release `legacy-bridge-status`; skips `record=probe` CRs)".

### 5.5 Section 10.3 / 12

- Add `notification-service` to the PDB list (`minAvailable: 1`). This is already in the list as "notification".
- NetworkPolicy line: "notification egress to the internet **except pod/service CIDRs**".

### 5.6 Cycle 16 entry, add one step

```
  - Notifications: flip each source `record=probe` BEFORE disabling it in legacy (the detector state follows the record); import production
    `notifications.json` (token into Secret `si-notify-webhooks`, by the user); set `enabled=false` in legacy-core and `enabled=true` in
    notification-service in the same step (otherwise both send).
```

## 6. `deploy/README.md`: new section 5.x "Cycle 10: notification-service" (number assigned at merge)

```
### 5.x Cycle 10: notification-service

# 1. platform (main session, serial): EVENTS subject si.v1.health.>, CNPG role notify, NATS permissions (cycle10 snippets 1-3)
# 2. images (Kaniko): notification-service 1.0.0, legacy-bridge 1.3.0 (ECR streaminsight/notification-service, streaminsight/legacy-bridge)
# 3. deploy/notification-service/db-init.sh            # database + role notify, Secret notify-db-credentials
# 4. helm install legacy-bridge-events deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-events.yaml
#    helm install legacy-bridge-status deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-status.yaml
#    check: KV SOURCE_STATE has 13 legacy entries (engine_hint=legacy); SI_LEGACY_BRIDGE/status fresh
# 5. helm upgrade alarm-service ... --set publishRecorded=true --reset-then-reuse-values
# 6. helm install notification-service deploy/notification-service -n streaminsight-staging   # enabled=false, route.enabled=false
#    Secret si-notify-webhooks is created empty by the chart (lookup, resource-policy keep): NEVER put webhook URLs or tokens in values or git
# 7. tests: scratch release notification-service-c10 in si-c10-scratch (testMode + redirect to the mock), tests/cycle10/run-all.sh
# Rollback: helm rollback per release; publishRecorded=false; uninstall the two new bridge releases (other bridge releases untouched)
```

Note for the README's state table: production notification settings stay on production until cycle 16. Staging legacy-core has notifications disabled.

## 7. Not shared, for information

- `docs/cycle10-*.md`, `services/notification-service/`, `deploy/notification-service/`, `tests/cycle10/` belong to the cycle.
- `services/legacy-bridge/` and `deploy/legacy-bridge/` (1.3.0: `status` mode, `events` spec, `values-status.yaml`, `values-events.yaml`) are owned
  by cycle 10 for this change. This must be coordinated with cycle 9 if it is still editing the same tree: merge cycle 9's fixes first.

## 8. Added by the coder (2026-11-07), after the implementation: corrections and additions to sections 1-7 (still nothing applied)

Notes: `docs/cycle10-implementation.md`. Charts: `deploy/notification-service` 0.1.0, `deploy/legacy-bridge` 0.4.0 (app 1.3.0).

### 8.1 NATS permissions (section 2 corrected to what the code does)
- **notification-service user**
  - `EVENTS`: `$JS.API.STREAM.INFO.EVENTS`, `$JS.API.CONSUMER.CREATE.EVENTS.>`, `$JS.API.CONSUMER.DELETE.EVENTS.>` (two ordered consumers, filters `si.v1.alarm.recorded` and `si.v1.health.event`), plus the delivery inbox `_INBOX.>`.
  - **Both KV buckets are WATCHED** (not read with `get`): `SOURCE_STATE` all keys, `SI_LEGACY_BRIDGE` key `status`. That needs `$JS.API.CONSUMER.CREATE.KV_SOURCE_STATE.>`, `$JS.API.CONSUMER.CREATE.KV_SI_LEGACY_BRIDGE.>`, `$JS.API.STREAM.INFO.KV_SOURCE_STATE`, `$JS.API.STREAM.INFO.KV_SI_LEGACY_BRIDGE` and subscribe on `$KV.SOURCE_STATE.>`, `$KV.SI_LEGACY_BRIDGE.status`.
  - No publish rights except the JetStream API subjects above.
- **legacy-bridge user** (shared by all bridge releases): publish `si.v1.health.event`; KV put on `$KV.SOURCE_STATE.>` and (already held for the cursors) `$KV.SI_LEGACY_BRIDGE.>`. The `status` release does a plain `put` per source (no CAS) every 2 s.
- **Scratch release** (tests): the tester creates buckets `SOURCE_STATE_C10` and `SI_LEGACY_BRIDGE_C10` (`tests/cycle10/scratch.sh`, `lib10 kv-create`) and needs an admin-ish NATS user for them and for publishing synthetic `si.v1.alarm.recorded` envelopes.

### 8.2 `deploy/README.md` section 5.x (replaces the commands of section 6 where they differ)
```
# 4. helm upgrade --install legacy-bridge-events deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-events.yaml --set image.repository=<ecr>/streaminsight/legacy-bridge --set image.tag=1.3.0-<sha7>
#    helm upgrade --install legacy-bridge-status deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-status.yaml  (same image flags; creates a SA + a read-only LiveSource Role in streaminsight-ingest, mounts no PVC)
# 6. helm upgrade --install notification-service deploy/notification-service -n streaminsight-staging --set image.repository=<ecr>/streaminsight/notification-service --set image.tag=1.0.0-<sha7>
#    chart defaults: 2 replicas, route OFF, NetworkPolicy ON (apiServerCidrs 192.0.2.105/32), timezone UTC (Q5 open), defaultInstance tsanalyzer.
#    The first install has settings enabled=false (the monolith's DEFAULTS); the Secret si-notify-webhooks is created empty and kept on uninstall.
# 7. NT_IMAGE=<ecr>/streaminsight/notification-service:1.0.0-<sha7> tests/cycle10/scratch.sh && tests/cycle10/run-all.sh
```
The three existing bridge releases (alarms, scte35, metrics) are NOT upgraded to 1.3.0 by this cycle; the chart renders them as before (`tests/cycle9/test_helm.py`, expects the 1.3.0 version labels).

### 8.3 Platform notes
- The `streaminsight-ingest` Roles (`legacy-bridge-status`: `livesources` get/list; `notification-service-livesources`: get/list/watch) are created by the charts in that namespace: the installing identity needs rights there (same as the source-controller chart).
- The scratch namespace `si-c10-scratch` is created by `tests/cycle10/scratch.sh` with `pod-security.kubernetes.io/enforce=baseline`; the DB Secret is copied from `streaminsight-staging` (never printed).
- k3s NetworkPolicy: the chart's egress rule for the API server is the node address (`networkPolicy.apiServerCidrs`), not the `kubernetes` Service address; confirm for this cluster.
- Plan 5.5: keep "notification egress to the internet except pod/service CIDRs"; the rule is `networkPolicy.exceptCidrs` (10.42.0.0/16, 10.43.0.0/16 on this k3s).
- Plan 4.2 row 8: the service reads LiveSources (read-only) in addition to what the row lists; add `LiveSource` (read) to the row's inputs.

## 9. Timezone for the UI (1.0.1; do not implement the UI part now)

- Single source of truth for "which zone do we show": `GET /v1/notifications/settings` -> `timezone.effective` (IANA name) and `timezone.mode` (`utc` | `server` | `zone:<IANA>`); changed with `POST /v1/notifications/settings {"timezone": ...}`. Persisted as `runtime_settings.timezone` in database `notify`. Default `server` = America/New_York (production server zone, EST -0500).
- Plan 4.2 row 8: add `/v1/notifications/settings` (runtime settings, timezone) to the routes. Gateway route: the chart's `/v1/notifications` prefix already covers it.
- A later cycle: make the web UI (`web-ui`) and other services format displayed times with that zone (read it once at load and on change), or move the key into a shared settings service. No platform change is needed now.
- Chart values: `config.serverTimezone: America/New_York`, `config.defaultInstance: localhost.localdomain`; the pod `TZ` env was removed.
- Decisions recorded: Q4 instance name `localhost.localdomain`, Q10 direct egress to api.telegram.org:443 (`config.httpsProxy` only if needed), Q7 the user copies the Telegram token into Secret `si-notify-webhooks` (no agent reads or writes it), Q8 `legacy-bridge-events` is added (section 8.2).

## 10. Failure visibility (1.0.2): what other parts must know

- New routes (covered by the existing `/v1/notifications` prefix): `GET /v1/notifications/dead-letter`, `POST /v1/notifications/dead-letter/{id}/retry`, `POST /v1/notifications/dead-letter/retry-all`; status gains `status` / `delivery`. Plan 4.2 row 8: add them to the route list.
- **Prometheus**: scrape `notification-service` pods (`/metrics`, port 8080). Series: `dead_letter_depth`, `dead_letter_oldest_age_seconds`, `notifications_degraded`, `notifications_failing`, `notifications_failed_total{channel}`, `notifications_consecutive_failures{channel}`, `last_success_age_seconds{channel}`. The example rules (NotificationsDeadLetter, NotificationsAllChannelsFailing, NotificationChannelFailing, NotificationChannelSilent) are in `docs/cycle10-implementation.md` section 8; install them where the cluster's alerting lives (main session; the chart ships none because the Prometheus Operator CRDs are not assumed).
- **UI contract**: the red banner / badge fields are listed in `docs/cycle10-implementation.md` section 8 ("UI contract"): `status`, `status_message`, `delivery.dead_letter.count`, `delivery.channels[*]`, and the retry calls. UI work is a later cycle.
- **Fallback when all channels fail**: status `failing` + `notifications_failing 1` + the heartbeat stops. Keep the external heartbeat monitor (`heartbeat_url`) alerting on a missing ping; it is the signal that works even if Prometheus and the UI are not watched.
- Q9: EVENTS growth stays the main session's decision (ask before changing the stream); nothing in this release touches it. Defaults confirmed: Q1 parity + visibility, Q2 resend, Q3 heartbeat only while healthy, Q6 1 h.

## 11. PostgreSQL connection budget (1.0.3)

- `si-pg` `max_connections=100` is shared by every service. notification-service now uses at most `database.poolMax` (5) per pod: 10 steady, 15 during a rollout, +5 scratch, +2 migrate Job. Add this to the platform's connection budget table; check `lib10 pg-connections` after deploy.
- Alarm-service and metrics-service do not leak (per-operation connections / bounded idle pool) but have no hard cap; consider the same cap when sizing cycle 14.
