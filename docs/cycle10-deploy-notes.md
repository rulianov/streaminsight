# Cycle 10 deploy notes (2026-11-08 evening, user-approved; routes OFF) - PARTIAL, STOPPED ON TWO BLOCKERS

Built from commit e4a44be (main). Registry 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>, immutable tags.

## Blockers (need a decision or a fix)
1. **notification-service 1.0.2 leaks PostgreSQL connections (code defect, for the coder).** `store.py` `PgStore._conn` opens one psycopg connection per THREAD
   (`threading.local`) and keeps every connection in `self._all`; `api.py` uses `ThreadingHTTPServer`, i.e. a new thread per HTTP request, so every request
   (readiness/liveness probes, API calls, gate polling) leaves one idle connection that is never closed until process exit. Within about 14 minutes the two main
   pods held 30 + 24 and the two scratch pods 16 + 14 connections: `max_connections` (100) of the SHARED si-pg was exhausted
   ("remaining connection slots are reserved for roles with the SUPERUSER attribute"). Other services' pools (catalog 4, scte35 2, ...) were at risk during that window;
   I saw no failure of theirs, but did not look at their logs. Mitigation applied: both deployments scaled to 0 (connections dropped to normal at once).
   Fix suggestion: a small bounded pool (psycopg_pool, max 4-6 per pod) or one connection per long-lived role (dispatcher, sender workers, one lock-guarded connection for HTTP), and close on thread exit.
   Not redeployable until fixed (gates would hit the same wall). Add a gate: `pg_stat_activity` count per pod stays flat under 1,000 API requests.
2. **EVENTS subject `si.v1.health.>` NOT added: the permission system denied the `nats stream edit EVENTS` call** (kubectl exec into nats-box). Headroom was fine (G0: 102 MiB of 768 MiB used, 87 % free, so no
   size change is needed). Because of this, `legacy-bridge-events` is NOT installed (it would publish into a subject with no stream). Command to run (by the user or with a permission rule):
   `kubectl -n streaminsight-data exec deploy/nats-box -- nats --server nats://nats:4222 stream edit EVENTS --subjects "si.v1.scte35.>,si.v1.analysis.>,si.v1.alarm.>,si.v1.health.>" --force`
   Then: `helm upgrade --install legacy-bridge-events deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-events.yaml --set image.repository=<reg>/legacy-bridge --set image.tag=1.3.0-e4a44be`.
3. (Needs user approval, not done) alarm-service publishRecorded is `false` (rev 13): `si.v1.alarm.recorded` is not published, so notification-service sees no alarms. Apply with
   `helm upgrade alarm-service deploy/alarm-service -n streaminsight-staging --reset-then-reuse-values --set publishRecorded=true` only after approval.

## Platform changes made
- CNPG: role `notify` appended to Cluster si-pg by `deploy/notification-service/db-init.sh` (comment notification-service), Database CR `notify` applied (status.applied true), Secret streaminsight-data/notify-db-credentials
  (random password, never printed), Secret streaminsight-staging/notify-service-db (key uri). Cluster healthy; managed roles reconciled incl. notify. (deploy/platform/cnpg/cluster.yaml still lacks `notify`; same follow-up as for metrics.)
- ECR: repository `streaminsight/notification-service` created (IMMUTABLE by build.sh). Tags pushed: only the two below.
- NATS: no auth/permissions in force (account $G, no users): section 2 permissions need nothing. KV buckets present: SOURCE_STATE (13 values now), SI_LEGACY_BRIDGE, SOURCE_STATE_SHADOW. Streams untouched (see blocker 2).
- Scratch: namespace si-c10-scratch (pod-security baseline) created by tests/cycle10/scratch.sh, KV buckets SOURCE_STATE_C10 and SI_LEGACY_BRIDGE_C10, schema c10scratch in database notify, mock webhook, driver pod si10-drv, release notification-service-c10 (test mode, no internet egress).
  Left in place (99-cleanup.sh deletes the namespace, which needs your approval, so it was NOT run).
- Transient: a throwaway NetworkPolicy + pod `si10-nptest` in streaminsight-staging (deleted).

## Images
| Service | Tag | Digest | Kaniko Job |
|---|---|---|---|
| notification-service 1.0.2 | 1.0.2-e4a44be | sha256:af37a6935c41a84955fa105758121873a5ded8db7962c84b857fb817276a80ff | kaniko-notification-service-1-0-2-e4a44be-221949 |
| legacy-bridge 1.3.0 | 1.3.0-e4a44be | sha256:ff87abf48257e658c25b5526e02f18eb8b1a393b4b288d6ccdcb44ca1ffd97ef | (second Kaniko Job, ns streaminsight-build) |

## Releases
- `legacy-bridge-status` (ns streaminsight-ingest, chart 0.4.0, rev 1): `helm upgrade --install legacy-bridge-status deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-status.yaml --set image.repository=<reg>/legacy-bridge --set image.tag=1.3.0-e4a44be --wait`.
  1/1 Ready, 0 restarts after 15 min. SOURCE_STATE holds 13 keys (the 13 LiveSource names, engine legacy), SI_LEGACY_BRIDGE/status `{"ok":true,"count":13,"error":null,"producer":"legacy-bridge@1.3.0"}`, refreshed every 2 s.
  "record=probe skipped" could not be observed live: all 13 CRs are still legacy (no record annotation), so nothing to skip.
- `notification-service` (ns streaminsight-staging, chart 0.1.2, rev 1): `helm upgrade --install notification-service deploy/notification-service -n streaminsight-staging --set image.repository=<reg>/notification-service --set image.tag=1.0.2-e4a44be --wait`.
  Route OFF (no HTTPRoute), NetworkPolicy ON, settings enabled=false, Secret si-notify-webhooks created empty by the chart (contents never read). Before scaling to 0: 2/2 Ready, 0 restarts, leader elected (epoch 1), migrate hook ok,
  /healthz ok, /v1/notifications/status ok (feeds ok, lag alarm 0 / health 0, timezone server = America/New_York EST, instance localhost.localdomain), kv.watching SOURCE_STATE, both ingest consumers subscribed.
  **Currently scaled to 0 (`kubectl -n streaminsight-staging scale deploy notification-service --replicas=0`; the helm value still says 2: a `helm upgrade` would bring it back, so do not upgrade before the fix).**
- `legacy-bridge-events`: NOT installed (blocker 2).
- Untouched: legacy-bridge rev 5, legacy-bridge-scte35, legacy-bridge-metrics, alarm-service rev 13, metrics-service, legacy-core, all LiveSources, routes.

## NetworkPolicy check (apiServerCidrs 192.0.2.105/32)
Test pod with a policy allowing only DNS + 192.0.2.105/32 on 6443/443: 192.0.2.105:6443 OPEN, kubernetes.default.svc:443 OPEN, 10.43.0.1:443 OPEN (DNAT to the node), NATS service BLOCKED. Works.
Note: enforcement lags a policy's creation by about 15-40 s (the first test, run right after creating the policy and pod together, showed everything open).

## Gates run
- G0 (00-preconditions.sh): 13 pass, 1 fail. EVENTS 87 % free PASS; main release 2 Ready PASS; test mode only on scratch PASS; scratch has no 0.0.0.0/0 rule and cannot reach a public 443 PASS; main reaches the apiserver PASS;
  main enabled=false, 0 channels, no HTTPRoute PASS. FAIL: publishRecorded is false (blocker 3). Also `check-fake-secrets` crashed with `NameError: check_fake_secrets` (function missing from lib10.py: harness bug, not run).
- G3 (01-g3-parity.sh): not completed. Harness bug 1: lib10.py defined the G3 function under the name `main` (shadowed by the real `main`), so `check_parity` was a NameError; I renamed it to `check_parity` in tests/cycle10/lib10.py (one line, committed). Run 2 then hit blocker 1 (DB connection slots exhausted).
  Side effect: two rounds of synthetic `si.v1.alarm.recorded` (sources c10-par-*, c10-grp-*, up to 120 per round) were published to the shared EVENTS stream by the gate; only the scratch release (and the disabled main release) read them; they age out with the stream.
- G6, G7, G8, G4, G5, G9, G11, G12: NOT run (service not runnable until blocker 1 is fixed; G6 needs publishRecorded only for the real path). Nothing was sent to any webhook (mock only; the scratch has no internet egress; no Telegram/Slack traffic).

## Rollback
- `kubectl -n streaminsight-staging scale deploy notification-service --replicas=0` (already) or `helm uninstall notification-service -n streaminsight-staging` (Secrets si-notify-webhooks, notify-service-db and database/role stay).
- `helm uninstall legacy-bridge-status -n streaminsight-ingest` (KV SOURCE_STATE entries expire in 90 s; SI_LEGACY_BRIDGE key `status` stays).
- Scratch: `helm uninstall notification-service-c10 -n si-c10-scratch`, namespace deletion needs approval.
- Database/role removal is a deletion of data and needs explicit approval.

---

# Continuation (2026-11-08 22:50 PST to 2026-11-09 01:00 PST): both blockers resolved, 1.0.3 deployed, scratch gates run

## User-approved shared changes (only these two)
**(A) NATS stream EVENTS: subject `si.v1.health.>` added.** Command: `nats stream edit EVENTS --subjects "si.v1.scte35.>,si.v1.analysis.>,si.v1.alarm.>,si.v1.health.>" --force` (via nats-box). Config before/after saved in
`docs/cycle10-events-config-before.json` and `docs/cycle10-events-config-after.json`; the diff of the full config is exactly one line: `subjects` gained `si.v1.health.>` (retention limits, max_bytes 768 MiB,
max_age 7 d, file storage, 1 replica, discard old, duplicate_window 120 s all unchanged). Messages (161,776 then) kept. Rollback: `nats stream edit EVENTS --subjects "si.v1.scte35.>,si.v1.analysis.>,si.v1.alarm.>" --force`.
No `si.v1.health.*` message exists yet (legacy-bridge-events started at the current end of the legacy `events` table, nothing new yet).

**(B) alarm-service rev 13 -> 14: publishRecorded=true.** NOTE: the key in the chart is `config.publishRecorded` (`_helpers.tpl:51`, `AL_PUBLISH_RECORDED`); a top-level `--set publishRecorded=true` (as written in the task and in blocker 3
above) would be ignored. I used `helm upgrade alarm-service deploy/alarm-service -n streaminsight-staging --reset-then-reuse-values --set config.publishRecorded=true`. Before the upgrade, `--dry-run=server` rendered a
manifest differing from the live one in exactly two lines (`AL_PUBLISH_RECORDED` of the api and ingest Deployments, "false" -> "true"). After: `helm get values -a` diff = that one value; images, replicas, HPA 2..6 unchanged.
Rolling update finished (api 2/2, ingest 1/1), log `ingest.starting ... publish_recorded: true`, `outbox.published`, 0 error lines, HPA 7 % CPU. `si.v1.alarm.recorded` now flows (8,871 messages in EVENTS, incl. the gates' synthetic ones).
Rollback: `helm rollback alarm-service 13 -n streaminsight-staging`.

## Image
notification-service 1.0.3-5527ae3, `123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/notification-service:1.0.3-5527ae3` digest `sha256:2bc5b3647a38edc97106ddefdf803b28a810d1e244d7e33909fe80ae4bbfb349` (Kaniko, immutable).

## Releases now
- `legacy-bridge-events` (ns streaminsight-ingest, rev 1, chart 0.4.0, values-events.yaml, image legacy-bridge 1.3.0-e4a44be): 1/1 Running. Rollback: `helm uninstall legacy-bridge-events -n streaminsight-ingest`.
- `notification-service` (staging) rev 2: `helm upgrade ... --reset-then-reuse-values --set image.tag=1.0.3-5527ae3`, helm replicaCount 2 -> 2/2 Ready, leader elected, migrate hook ok, enabled=false, 0 channels, no HTTPRoute, Secret si-notify-webhooks empty and never read.
  Rollback: `helm rollback notification-service 1 -n streaminsight-staging` (1.0.2 leaks connections: prefer `kubectl -n streaminsight-staging scale deploy notification-service --replicas=0`).
- `notification-service-c10` (scratch) upgraded to 1.0.3-5527ae3, 2/2 Ready. It is at helm rev 11 because G6 upgrade/rollback modes make revisions (all 1.0.3).
- PostgreSQL connection watch (every 15 s for 30 min after the upgrade, then spot checks): server total 24..27 of 100 (baseline without us 16), notification-service 8..10 (cap 15), never above 29 even during the 4,000-request burst. The scale-to-0 trigger (> 80) never fired.
  Note: application_name is cut at 63 characters, so both pods of a release show up under one name (`notification-service-<pod hash>-api|bg`); the per-name count is per release, not per pod.

## Harness defects found and fixed in tests/cycle10 (not service code)
1. Scratch Secret `si-notify-webhooks-c10` did not exist (the scratch chart upgrade does not create it, the earlier 1.0.2 install had no running secret refresh), so every delivery dead-lettered "destination is not configured" (`secret.read_failed 404`). I created it empty in si-c10-scratch
   (`kubectl create secret generic si-notify-webhooks-c10`, labelled part-of=cycle10-scratch; the service fills it with the fake webhook URLs). `scratch.sh` should create it.
2. G3 compared against the monolith render in the driver pod's UTC; the service renders in the server timezone America/New_York (1.0.1 decision). `check_parity` now sets TZ=America/New_York. Also the batch size/rate: the monolith caps max_per_minute at 60, so 0.4 s intervals get
   digested and give only ~150 requests; the par batch is now 80 alarms at 1.1 s (and the gate waits for the outbox before the group batch): 243 requests.
3. G6 `check_ledger` counted deliveries of earlier runs (item_keys 100 vs 50 ...) and demanded every subject on a card although group cards show 8 lines + "+N more": now only this run's deliveries and "+N more" tolerated.
4. `count_body` (G7) searched the raw body, in which "×" is `×`: it can never match "repeated 4× in 5 min". Now matches the decoded body.
5. G5 flip stage started while the previous stage's probe was still down, so the "Input restored" after the flips was legitimate: the stage now first restores the input.
6. G7(a) and G6 must not be re-run within 5 min of each other for the same source (repeat window 300 s); `wait_for ... test "$(mock_count)" -ge 1` evaluates once (prints a spurious "timeout waiting for: first alarm sent"; harmless).
7. New gate script `11-pg-connection-cap.sh` (G13).
Scratch state: the schema c10scratch was dropped and recreated once (helm upgrade re-ran the migrate hook) after the first polluted run.

## Scratch objects created by this session (none deleted; namespace deletion still needs approval)
Secret si-notify-webhooks-c10; LiveSources ls-c10-in-1..3 deleted by the gates themselves; synthetic alarms c10-par-*, c10-grp-*, c10-kill*-*, c10-out-*, c10-dig-01, c10-f* in EVENTS (age out in 7 d). 99-cleanup.sh NOT run (it deletes the namespace).
Nothing was sent to Telegram, Slack or any real webhook (mock only, scratch has no internet egress; G0 guards pass).
