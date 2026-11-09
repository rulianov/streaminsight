# Cycle 10 (notification-service 1.0.3-5527ae3) - cluster results, scratch release + mock webhook only (2026-11-09)

Not run on purpose: G4b (24 h shadow), G10 (needs a scratch legacy-core), G5 with the real cycle 13 fixture. Route OFF, main release enabled=false.

| Gate | Result | Detail |
|---|---|---|
| G0 preconditions | PASS 15/15 | EVENTS 87 % free and takes si.v1.alarm.recorded; publishRecorded true; only fake secrets; scratch has no internet egress; main release 2 Ready, 0 channels, no HTTPRoute |
| G3 parity | PASS | 243 requests, 3 channel types, 0 differences against the monolith render (after fixing the TZ and batch size of the harness) |
| G6 leader kill (5 runs) | PASS 26/26 | 0 duplicates, 50 items each run, 0 in-doubt resends |
| G6 upgrade (2 runs) / rollback (2 runs) | PASS 11/11, 11/11 | |
| G7 state across a kill | PASS | (a) one digest "repeated 4x in 5 min" and exactly 2 requests; (b) one "Input down", one "Input restored" |
| G8 delivery failures | PASS 8/8 | 500,500,200 -> attempts 3; dead + other channel fine + retry once; 429 Retry-After honoured; hang timeout; token redacted |
| G4a input down | PASS 5/5 | down after 19 s, restored after 10 s, frozen while feed stale, no grace after take-over |
| G5 scratch probe feed | PASS 2/2 | vanished probe -> "Receiver restarting"; record flips cause no notification |
| G9 outages | 11 pass, 1 FAIL (test limitation) | NATS blocked 60 s: 30/30 delivered. PostgreSQL blocked 60 s: 30/30 delivered, no false transitions; the check "API answers 503 while PG unreachable" got 200: the NetworkPolicy does not cut established (pooled) connections, so the API kept using them. Not shown to be a defect; inconclusive for the 503 path (unit test_pool covers 503 on exhaustion) |
| G11 security | PASS 13/13 | 0 canary hits (NATS, DB, API, logs, Events, ConfigMaps), RBAC as designed |
| G12 resources | CPU PASS (2m), RSS PASS (84 Mi); latency INCONCLUSIVE | only 2 real staging P1 alarms in 30 min (quiet staging), 30 needed; p99 of those < 5 s |
| G13 PostgreSQL connection cap (new, 11-pg-connection-cap.sh) | PASS 3/3 | 1,000 requests x 4 pods (2 scratch + 2 main, all 200): notification-service connections 8 before, peak 12 (cap 20 for 4 pods), 10 after 130 s idle and flat 30 s later; server total peak 29 of 100 |

PostgreSQL watch over the first 30 minutes of the 1.0.3 deploy: server total 24..27, notification-service 8..10, never above 29. Scale-to-0 trigger (80) never reached.

## Defects for the coder
- None in notification-service 1.0.3 found. Observations: idle count stays at 2 api connections per pod once warmed (not shrinking to 1); application_name is truncated at 63 characters, so pods of one release share a name (consider a short name e.g. `ns-<pod suffix>-api`).
- chart: the scratch Secret is not created (`scratch=true` path); `scratch.sh` must create `si-notify-webhooks-c10`.
- Harness fixes are in tests/cycle10 (list in docs/cycle10-deploy-notes.md).
- alarm-service: `publishRecorded` lives at `config.publishRecorded` (docs and the plan say the top-level name).

## Rollback
See docs/cycle10-deploy-notes.md (alarm-service: `helm rollback alarm-service 13 -n streaminsight-staging`; EVENTS subject removal; `helm uninstall legacy-bridge-events -n streaminsight-ingest`; notification-service scale to 0 or `helm rollback notification-service 1`).
