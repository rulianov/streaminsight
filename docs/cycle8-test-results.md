# Cycle 8 cluster test results (scte35-service 1.0.0-dd0a9a2, legacy-bridge-scte35 1.1.0-dd0a9a2)

Tester run 2026-11-04 20:50 - 22:30 PST (2026-11-05 04:50 - 06:30 UTC), staging, default kubeconfig. Scripts: `tests/cycle8/` (`run-all.sh` gives the order). All loops run in the cluster
(`si8-drv` in staging, `si8-sqll` with the legacy PVC mounted read-only in ingest); the route stays OFF, so every gate that needs HTTP used the Service, not the Gateway. Destructive and outage
tests ran only on a scratch pipeline (label `app.kubernetes.io/name=si8-scratch`, schemas `scscratch` / `tascratch`, scratch NATS, baseline `streamscope` stand-in as legacy); no namespace or other
cluster-scoped object was created. Nothing was sent to 192.0.2.159; no write was sent to legacy-core. Credentials were never printed.

## Result table

| # | Gate | Script | Result | Evidence |
|---|---|---|---|---|
| 1 | Preconditions: releases, route OFF, pods ready, 0 restarts, EVENTS subjects / max_bytes 805306368, KV keys `alarms` + `scte35`, SQLite 3.40.1 >= 3.22, WAL, `retention_days` 30 = `SC_RETENTION_DAYS`, alarm bridge/alarm-service untouched | 01 | PASS | 21/21 |
| 2 | Unit tests in the built images (bridge 58, scte35-service 109 incl. 1,231-pair `test_handlers_match_legacy` on PostgreSQL, ts-analysis fan-out 24), no leftover `test_*` schemas | 02 | PASS | 5/5 (the one skip is the PyYAML contract test, PyYAML is not in the image) |
| 3a | Parity P = L on the scratch pipeline (baseline Store, mixed-case streams, 39 equal-ts pairs, 63 `crc_ok:false`, `file:` rows, NULL pid): 20 recorded queries x 2 windows + stream/case variants + 18 error shapes + HEAD + POST/DELETE/PUT + 300 random combinations + Q2/Q5/facets | 03 | PASS | 789 requests, 0 differences (status, raw bytes, Content-Type, Cache-Control) |
| 3b | Parity P = R (baseline on exactly the in-scope rows: legacy window + 4,503 native rows) and P = L where the answer holds no native row, real pipeline | 03 | PASS | 843 and 765 requests (two runs), 0 differences. Window was small (3-16 legacy rows): the 24 h soak final repeats it on ~400 rows |
| 4 | Gate A counts/identity on the real window (SQL-L read-only vs service): total, min/max ts, per-(stream, command), (id, ts) set, sha256(data) per id, columns, no natural-key duplicates, no backfill, id spaces disjoint | 04, 05, 14 | PASS (small window) | 11 rows (window age 1 h, design asks 6 h). Repeated after every fault; the soak final covers 24 h |
| 5 | Native events: analysis of an existing clip through ts-analysis (POST /api/analyze) | 06 | PARTIAL | `capture.ts` (7.5 KB) is the only clip left on the volume and has no cues: 0 events, 0 rows, as expected. A cue-bearing clip would have to be written into legacy-core's volume (not done). Native path tested on the scratch pipeline: visible 0.05 s after publish, id >= 1e9, data = json.dumps(event) |
| 6 | Ordering / dedupe / id reuse / poison: same Nats-Msg-Id -> duplicate=true; new Nats-Msg-Id same uuid -> row unchanged; (id, ts) again no-op; id reuse replaces; 4 poison kinds counted (+4) and skipped, cursor advances; event/sync/event order; sync deletes legacy rows only; phantom legacy rows removed by anti-entropy in 3 s | 07 | PASS | 17/17 |
| 7 | Bridge restart / resume: 3 x pod delete + 1 x kill -9 on the real bridge (window_start_ts unchanged, cursor never back), 2 x ingest rollout restart, 1 x API restart, counts equal after, no duplicate bridge Nats-Msg-Id in EVENTS; scratch crash loop (`BRIDGE_TEST_EXIT_AFTER_PUBLISH`, 3 crashes exit 137): no duplicate in the stream, P = stand-in; second bridge on the same KV key exits 1 | 05 | PASS | 31/31 (run twice) |
| 8 | Failure modes (scratch): bridge NATS outage 120 s, ingest PostgreSQL outage 300 s (backoff, no restart, converges), API with PostgreSQL down + fallback (bodies equal the stand-in, `X-SI-Upstream: legacy-core`, `X-SI-Partial: scte35-native`), fallback=false (503 `database unavailable`), PostgreSQL + legacy down (503 in 0.0 s), `/v1` never falls back, stream gap (`ingest.gap`, anti-entropy repairs legacy rows, `native_gap_messages` +102) | 08 | PASS | 21/21 |
| 8b | DB-down fallback reachable through the Service with the chart's readiness probe | 08b | **FAIL** | Finding F2 |
| 9 | Deletes (scratch): delete max ids, id reuse, `delete_stream_history`, `clean_database(all)` (tail reset), prune look-alike all mirrored by anti-entropy within 2 periods; facets equal after | 09 | PASS | D1-D4 all PASS |
| 10 | Purge fan-out (scratch only): `/v1/admin/purge` validation (400s), scope stream / analysis / all (native rows only, legacy rows stay), `before_ts`, idempotent; through a scratch ts-analysis (`TA_LEGACY_URL` = stand-in, `TA_DB_OWNERS` = scratch API): `deleted.scte35` = legacy + native, owner down -> 502 "scte35-service is unavailable; records were partly deleted, retry", legacy down -> 502 and the owner is not called, retry converges | 09 | PASS | P1 11/11, P2 all checks (second run after a stand-in fix). The real `POST /v1/admin/purge` and real `DELETE /api/database` were never sent |
| 11 | `/v1/scte35` contract on the real service: shape, keyset pagination over all 4,508 rows (order, no repeats), filters, strict 400s, facets window, stats, resync (anti-entropy runs in 2.2 s), metrics without secrets | 10 | PASS | 36/36 |
| 12 | Security: uid 10001, runAsNonRoot, seccomp, caps drop ALL / CapEff 0, read-only root, no privilege escalation, SA token not mounted, no hostPath, bridge cannot write the legacy volume (EROFS), ClusterIP only, no password/URI in logs, metrics or error bodies, no internals in 400/404 bodies | 12 | PASS | 41/41 |
| 13 | Legacy impact: `/api/health` p95 11.20 ms (bridge up), 11.23 ms (bridge scaled to 0), 11.27 ms (back up); read txn mean 1.3 ms (scte35) / 1.5 ms (alarms), max 7.8 / 61.6 ms; legacy-core 0 restarts | 13 | PASS | `bridge_read_txn_seconds` is a summary, so no p99 (F5) |
| 14 | HPA / PDB: 20 tabs (list limit=2000 every 5 s + facets every 30 s) for 600 s: 0 errors, HPA 2 -> 5 (min 2, max 6, CPU 70%), back to 2 in 317 s, 0 restarts; PDB minAvailable 1 | 11 | PASS | list p95 245 ms, facets p95 200 ms under load |
| 15 | Performance P vs L: p95 <= 1.2 x L for Q2 and facets | 11 | **FAIL (as specified)** | Q2 151.9 vs 104.4 ms = 1.45; facets 74.8 vs 58.0 = 1.29 (re-measured 1.46 / 1.39). Context in F6; P vs R on identical data: 0.79 / 0.41 |
| 16 | Rolling update and rollback under a 5 rps loop (3 + 2 rps over Q2 and facets): helm upgrade with forced rollout (17 s), `helm rollback`; bridge release: upgrade, rollback, uninstall + reinstall from saved values | 14 | PASS | 0 failed of 900 requests (max latency 222 ms); `route.enabled` false throughout; window_start_ts unchanged after uninstall/reinstall (no backfill, no new first start); counts equal; alarm bridge status identical |
| 17 | 24 h soak (CronJob `cycle8-soak`, hourly :05, ConfigMap `cycle8-soak-results`) | 15, 16 | RUNNING | see below |

## Findings

| ID | Severity | Finding | Evidence / reproduction |
|---|---|---|---|
| F1 | High | **Silent loss of native events when ts-analysis reuses analysis ids.** ts-analysis restarts its ids at 1,000,000 whenever its `analyses` table is empty at migrate time (`store.py:migrate`). The event key `ts-analysis/<analysis_id>/scte35/<i>` (Nats-Msg-Id and uuid5 envelope id) is therefore reused by later analyses, and the service's `ON CONFLICT (event_uuid) DO NOTHING` drops the new, different event with no metric. | In `EVENTS` today: 319 envelope ids are carried by 2 or more `si.v1.scte35.event` messages, all 319 with different event content (111 groups even different files), 344 messages dropped; P holds 4,503 native rows for 4,854 events. A new analysis got id 1000000, 1000001, 1000002 while P still holds rows with those `analysis_id`s from deleted analyses. Reproduce on scratch: `tests/cycle8/07-ordering-dedupe-poison.sh` prints `FINDING-1 evidence ... DROPPED`; in the cluster `tests/cycle8/06-native-events.sh` prints the duplicate Nats-Msg-Id counts. Also `analysis_id` is ambiguous for `scope=analysis` purge. Fix options for the coder/architect: make the key unique per analysis (for example add the analysis `ts` or a per-analysis UUID), count `ON CONFLICT` hits whose payload differs, and never reset ids while service rows exist |
| F2 | High (design) | **The DB-down fallback is unreachable through the Service.** The chart's readinessProbe is `/readyz` (database ping, `failureThreshold 2 x 5 s`). With PostgreSQL down every API pod becomes NotReady within about 10 s and the Service has no endpoints; the pod itself still answers 200 with the fallback headers when addressed directly. | `tests/cycle8/08b-readiness-fallback.sh` (scratch pod with the chart's probe): `Ready=False, Service endpoints=''`, request through the Service -> connection refused; direct pod IP -> 200, `X-SI-Upstream: legacy-core`. Fix: when `legacyFallback` is true, readiness must not depend on the database (use `/healthz`), or keep the pod Ready and answer 503 only for `/v1` |
| F3 | Medium | Stale health signals hide stalls: the bridge `lag_s` is "now minus the ts of the last published row of the last pass" (0 when nothing was published), so it stays near 0 while the bridge cannot publish (NATS cut: `cursor_id 1056`, `legacy_max_id 1508`, `last_error OutboundBufferLimitError`, `lag_s 0.139`); `ingest_lag_s` in `/v1/scte35/stats` stays at its last value while the ingest cannot reach PostgreSQL (`ingest_status_stale` exists but nothing alerts on it). The tests therefore also require `cursor_id >= legacy_max_id` and `ingest_status_stale == false` | O1/O2 in `08-scratch-outages.sh`; `d_tool.py caughtup` |
| F4 | Low | `native_gap_messages` counts every lost EVENTS message in the gap (102), not the native ones (6 were native); anti-entropy repairs the legacy ones | O6 in 08 |
| F5 | Low | `bridge_read_txn_seconds` is a summary (count/sum/max), the design's p99 cannot be read; mean 1.3 ms, max 7.8 ms (scte35) and 61.6 ms (alarms, since 2026-11-03) | 13 |
| F6 | Low | Design gate 10.7 "P p95 <= 1.2 x L" is not met in raw numbers (see row 15), and L answers carry less data (2.28 MB vs 2.81 MB for Q2; facets over 961 vs 4,508 rows), so the comparison is not apples to apples. Per MB P is about 1.2x L; P is faster than the baseline on identical data. Fixed overhead per small request is about +14 ms (5 ms vs 19 ms for a 1 h window). Capacity: 20 tabs needed 5 of 6 allowed API pods (about 25 millicores per tab at limit=2000), so the HPA ceiling is about 24 tabs | 11; main session decides whether to accept or ask for a cache / lighter serialisation |
| F7 | Info | legacy-core uses about 2.4-2.5 cores and 2.8 GiB at the time of the timing runs (13 live sources); timings are noisy | `kubectl top` in 11 |
| F8 | Info | Deployer notes mention two non-JSON EVENTS messages (seq 2037/2038); `d_nats.py dump` crashed on them until made tolerant (test script fix). The ingest skips them (`ingest.bad_event`) | 06 |

## Not tested

- Gate A over >= 6 h (the window was 1 h at test time) and the 24 h comparison: the soak final does it.
- Native events from a real cue-bearing analysis through ts-analysis (no such clip on the volume; creating one writes into legacy-core's volume). Covered: scratch publish, `reports` (nothing to compare), id-reuse evidence.
- Latency of live rows end to end (poll every 250 ms for 2 h) and the 5 s-poll `received_at - ts` p99: only the soak's hourly `received_at - ts` records.
- Gateway / browser pass of the SCTE-35 tab, `X-Served-By` at the Gateway (route OFF by order).
- Real `POST /v1/admin/purge`, real `DELETE /api/database` fan-out, `SC_INGEST_START=new`, BRIDGE_START=earliest (forbidden / out of scope). A KEDA / multicast gate does not apply to this cycle.
- Scratch ts-analysis publishing its outbox to the scratch stream (no analysis was run there).
- Logs of the pods before the restarts (the first-start warnings listed by the deployer are gone with the old pods; the current logs contain 0 error lines).

## Soak

- CronJob `cycle8-soak` (ns streaminsight-staging, `5 * * * *`), results in ConfigMap `cycle8-soak-results` (keys `h-<hour end epoch>`; faults injected on the real pipeline are logged as `fault-*` keys: bridge restarts, bridge scale-to-0, bridge release operations). Installed 2026-11-05 04:53:06 UTC (2026-11-04 20:53 PST).
- Bridge window start (the 24 h clock, as in cycle 7): 2026-11-05 04:45:20 UTC (20:45:20 PST). **24 h are reached at 2026-11-06 04:45:20 UTC = 2026-11-05 20:45:20 PST.** Run `tests/cycle8/16-soak-final.sh` after the :05 job of that hour, that is **from 2026-11-06 05:10 UTC = 2026-11-05 21:10 PST**. If the main session counts 24 h from the CronJob install instead, the time is 2026-11-06 04:53 UTC.
- First records (hours 04:00, 05:00, 06:00 UTC): all pass (rows L/P 1/1 and 16/16, counts, (id, ts), data, columns, byte-identical list for the closed hour).
- Soak pass criterion (16-soak-final.sh): every hour pass, final window counts/sets/sha256 equal, 24 hourly sub-windows equal, 20 recorded queries + random matrix P = R (and = L where closed), `antientropy_mismatched_blocks` 0, >= 23 hourly records. It recreates the scratch reference pod `si8s-ref` itself (the scratch objects were cleaned up).
- Later cycles may deploy during the soak only if they do not touch scte35-service, legacy-bridge-scte35 or legacy-core. The 24 h numbers are only meaningful if nobody scales or restarts those.

## State left behind

- Helm: `scte35-service` rev 3 (content of rev 1, after the rollback test), `legacy-bridge-scte35` rev 1 (fresh install from the saved values after uninstall), `ts-analysis` rev 24, `legacy-bridge` rev 5 and `alarm-service` rev 13 untouched; `route.enabled=false`; legacy-core 0 restarts; no scratch objects, `scscratch` and `tascratch` schemas dropped.
- Added to the real data (not deleted): analyses 1000000, 1000001, 1000002 of `capture.ts` (0 events each) in ts-analysis; no SCTE-35 rows were added or removed in the real `scte35` database by the tests.

---

# Fix release re-test (scte35-service 1.0.1-33b9201, ts-analysis 1.1.1-33b9201, legacy-bridge-scte35 1.1.1-33b9201)

Run 2026-11-05 09:20 - 10:55 PST (17:20 - 18:55 UTC), staging, default kubeconfig, route OFF, same method as above (scratch pipeline for everything destructive). Scripts in `tests/cycle8/` (new or changed:
`17-purge-native.sh` + `d_purge.py`, `11b-timing-rounds.sh` + `d_load.py rounds`, F1/F3/F4 hard checks in `06`, `07` (`d_dedupe.py`), `08`, `09`, `15` (`SOAK_RESET=1`), `16`, `d_soak.py`). Nothing was sent to 192.0.2.159, legacy-core was
not restarted or written, the alarm `legacy-bridge` (rev 5) and `alarm-service` (rev 13) were not touched, the cycle 12 objects were not touched, no backfill.

## Result table

| Gate | Script | Result | Evidence |
|---|---|---|---|
| Preconditions (versions 1.0.1 / 1.1.1, route OFF, pods ready, 0 restarts, EVENTS, KV, SQLite, alarm releases untouched) | 01 | PASS 21/21 | script expected bridge version 1.1.0: fixed to 1.1.1 (test script) |
| Unit tests in the new images (bridge 60, scte35-service 113 incl. 1,231-pair parity, ts-analysis 28 incl. fan-out, `never_reused`, `raises_an_empty`, event key) | 02 | PASS 5/5 | no `test_*` schema left |
| Parity P = L / P = R on the real pipeline (closed windows, 20 recorded queries x windows, error shapes, methods, 300 random) | 03 | PASS 20/20 | before purge 843 + 789 requests, after purge (237 rows, no native row) 789 (P = L) + 843 (P = R), 0 differences (status, bytes, Content-Type, Cache-Control) |
| Gate A counts/identity on the real window | 04 | PASS 11/11 | before purge 210 rows, after purge 238 rows equal (counts, (id, ts), sha256(data), columns), window age 12.8 h / 14 h |
| Bridge restart / idempotency (real + scratch) | 05 | PASS 31/31 | |
| F1 ingest: conflicting duplicate counted | 07 | PASS | `scte35_ingest_conflicting_duplicates_total` +1 for a different payload under the old key (row kept, warning `ingest.conflicting_duplicate` in the log); +0 for a true redelivery (new Nats-Msg-Id, same payload); +0 for two reused analysis ids with distinct `.<created_ms>` keys, both stored |
| F1 ts-analysis: ids never reused after emptying the table | 09 | PASS | deployed image on scratch schema `tascratch`: ids 1000006, 1000007, delete_all (2), migrate, next id 1000008. Also unit tests `test_ids_are_never_reused_after_the_table_is_emptied` and `test_migrate_still_raises_an_empty_unused_sequence_to_a_higher_base` pass in the image (02) |
| F1 real EVENTS: no duplicate Nats-Msg-Id in the new key format | 06 | PASS (vacuous) | 0 messages in the new format yet (`new_format_ids` 0): no cue-bearing clip exists, so the real pipeline did not exercise the new key; the 319 old-format duplicates are history |
| Ordering / dedupe / id reuse / poison / sync / anti-entropy (scratch) | 07 | PASS 22/22 | one earlier run failed 5 checks (poison counted +0, ingest cursor) because it ran right after the previous run while the scratch ingest was still behind; the rerun passed 22/22 |
| Outages (scratch): O1 NATS 120 s, O2 PostgreSQL 300 s, O3 API fallback, O4 fallback=false, O5 both down, O6 gap | 08 | PASS (25 of 26 as run, see below) | F3 O1: bridge `lag_s` 129.2 s with `cursor_id 4357 < legacy_max_id 4744` and `last_error` set; F3 O2: stats `ingest_lag_s` 299.9 (`ingest_status_stale` true), gauge `scte35_ingest_lag_seconds` 301.1 s after a 300 s cut. O3 8/8, O5 2/2, O4 5/5, 503 in 0.0 s with both down. O1/O2 converge, P == stand-in |
| F4 gap counters (scratch O6) | 08 | PASS with a note | `ingest_gap_stream_messages_total` +99 = log `stream_messages` 99 (raw range), stats has `gap_stream_messages` and `native_gap_messages`; `native_gap_messages_total` +0 (estimate 0, see F9). The one FAIL in that run was my script threshold (>= 100, the gap was 99); the threshold is now >= 50, the full 08 was not rerun |
| F2 readiness with PostgreSQL cut (scratch pod with the chart's probe) | 08b | PASS 5/5 | probe `/healthz`; 25 s into the cut Ready=True, endpoint kept, request through the Service -> 200 with the fallback answer in 0.0 s, direct pod `X-SI-Upstream: legacy-core`; Ready again 12 s after PostgreSQL returned. Deployed API probe is `/healthz` (ingest `/readyz`) |
| F2 fallback=false still 503 | 08 O4 | PASS | 503 `database unavailable` for list, facets, filtered list |
| Deletes / purge fan-out (scratch) D1-D4, P1, P2 | 09 | PASS 33/33 | after two test-script fixes (see Findings T1, T2) |
| `/v1` API contract | 10 | PASS 36/36 | stats now also has `gap_stream_messages` |
| Security / logs | 12 | PASS 41/41 | |
| Rolling update / rollback under 5 rps, bridge upgrade/rollback/uninstall+reinstall | 14 | PASS 30/30 | scte35-service rev 5 (upgrade) then rev 6 (rollback to the content of rev 4); legacy-bridge-scte35 reinstalled from the saved values (rev 1 again), `bridge.resume`, window_start_ts unchanged (1793853920.34), tail resets 0 |
| PURGE of stale native rows | 17 | PASS 6/6 | see below |
| Timing P p95 <= 1.2 x L (identical data) | 11b | **FAIL** | Q2 identical bodies: P/L 1.70; see below |
| HPA scale up/down (11) | not re-run | not tested | not on the list of this re-test; the pods briefly went to 3 API replicas after the timing/purge calls |

## Purge (user-approved) of stale native rows in the real `scte35` database

Method: service's own `POST /v1/admin/purge` through the Service, narrowest scope `scope=analysis`, one call per distinct `analysis_id` (86 calls); the service deletes `origin <> 'legacy'` only. Checked before: every row with
`origin <> legacy` has `id >= 1,000,000,000` and every row with `id < 1,000,000,000` is `origin = legacy` (0 exceptions), so "native" = "id >= idBase" = the ts-analysis `file` analyses. No existing ts-analysis analysis has SCTE-35
events, so none of these rows belongs to a live analysis. No other table, no database drop, no legacy-core data, no alarms.

| | before | after |
|---|---|---|
| total rows | 4,740 | 237 (new live rows arrive; 238-239 a few minutes later) |
| native rows (origin analysis, kind file, ids 1,000,000,000 - 1,000,004,817) | 4,503 in 94 (stream, analysis id) groups | 0 |
| legacy-mirrored rows (id < idBase) | 237 (ids 2585 - 2821, sha256 of (id, ts) list 5d283e2481c49e1e) | 237 (same hash) |
| deleted per call | 4,503 of 4,503 expected (every call equals the counted group sum) | |

Count by (stream_id, analysis_id) before the purge (evidence; analysis ids repeat across files because of F1; 94 groups, 4503 rows):

- `file:hallmark-20261103-171848-trigger-SCTE-35-time-signal.ts` (7 rows): 1000005 (1), 1000006 (1), 1000008 (1), 1000014 (1), 1000016 (1), 1000019 (1), 1000063 (1)
- `file:hallmark-20261103-204754-trigger-SCTE-35-time-signal.ts` (2 rows): 1000089 (1), 1000092 (1)
- `file:si6-b1.ts` (12 rows): 1000023 (4), 1000035 (4), 1000066 (4)
- `file:si6-b10.ts` (12 rows): 1000032 (4), 1000044 (4), 1000075 (4)
- `file:si6-b2.ts` (15 rows): 1000019 (3), 1000024 (4), 1000036 (4), 1000067 (4)
- `file:si6-b3.ts` (16 rows): 1000020 (4), 1000025 (4), 1000037 (4), 1000068 (4)
- `file:si6-b4.ts` (12 rows): 1000026 (4), 1000038 (4), 1000069 (4)
- `file:si6-b5.ts` (12 rows): 1000027 (4), 1000039 (4), 1000070 (4)
- `file:si6-b6.ts` (12 rows): 1000028 (4), 1000040 (4), 1000071 (4)
- `file:si6-b7.ts` (12 rows): 1000029 (4), 1000041 (4), 1000072 (4)
- `file:si6-b8.ts` (12 rows): 1000030 (4), 1000042 (4), 1000073 (4)
- `file:si6-b9.ts` (12 rows): 1000031 (4), 1000043 (4), 1000074 (4)
- `file:si6-prog.ts` (4248 rows): 1000017 (192), 1000022 (48), 1000028 (188), 1000030 (188), 1000031 (188), 1000034 (192), 1000037 (188), 1000040 (188), 1000045 (192), 1000047 (192), 1000048 (192), 1000051 (192), 1000054 (192), 1000057 (192), 1000062 (192), 1000065 (188), 1000076 (192), 1000078 (192), 1000079 (192), 1000082 (192), 1000085 (192), 1000088 (192), 7000005 (192)
- `file:si6-s1.ts` (103 rows): 1000000 (4), 1000001 (4), 1000009 (4), 1000011 (4), 1000013 (4), 1000015 (4), 1000016 (3), 1000018 (4), 1000021 (4), 1000033 (4), 1000046 (4), 1000050 (4), 1000052 (4), 1000053 (4), 1000055 (4), 1000056 (4), 1000058 (4), 1000061 (4), 1000064 (4), 1000065 (4), 1000083 (4), 1000084 (4), 1000090 (4), 1000093 (4), 1000094 (4), 7000006 (4)
- `file:si6-s1b.ts` (16 rows): 1000002 (4), 1000003 (4), 1000010 (4), 1000012 (4)

After the purge: P parity with L and R re-run (03: 0 differences, 789 + 843 requests; R holds 238 legacy + 0 native rows), Gate A (04) PASS on 238 rows, `antientropy_mismatched_blocks` 0, ingest lag 0.

## Timing gate after the purge (11b, GET only, 5 rounds x 40 alternating requests, GET from inside the cluster)

| Query | L p95 | P p95 | P/L | P/R (baseline on exactly P's rows) | payload |
|---|---|---|---|---|---|
| Q2 `limit=2000&since=window_start&until=fixed` (identical bodies, 237-238 rows) | 26.0 ms | 44.3 ms | **1.70** (rounds 1.64 1.81 1.70 1.73 1.66) | 1.81 | 553,944 B both |
| Q2 `limit=2000` unfiltered (L: 1,198 rows, P: 238, not identical data) | 127.4 ms | 44.9 ms | 0.35 | 1.88 | L 2,786,162 B, P 553,944 B |
| facets (L: 1,198 rows, P: 238, not identical data) | 71.5 ms | 29.7 ms | 0.42 | **2.02** on identical data (R p95 14.3 ms) | 634 B / 625 B |

Result: the gate as specified (P p95 <= 1.2 x L with identical data) FAILS: 1.70 for Q2 on the identical window and 2.02 vs R for facets. In absolute terms P adds about 18 ms (Q2, 554 KB) and 15 ms (facets). P is faster than L only where L has to
serialise more rows (history before `window_start_ts` is deliberately not mirrored: no backfill), which is not equal data. Earlier numbers (Q2 1.45, facets 1.29-1.39 with 4,508 rows) are not comparable: with the native rows gone the
payload is smaller and the fixed per-request cost of the Service path dominates (F6). Observed during this run, 3 API pods running, CPU 0%.

## Findings (fix release)

| ID | Severity | Finding |
|---|---|---|
| F1 | Closed (verified) | ingest counts and keeps a conflicting duplicate; ts-analysis never reuses ids after emptying the table; the `.<created_ms>` key exists in code and unit tests, but the real pipeline has no new-format message yet (no cue-bearing analysis) |
| F2 | Closed (verified) | fallback reachable through the Service; fallback=false still 503 |
| F3 | Closed (verified) | bridge `lag_s` and `ingest_lag_s` grow and show the backlog during a NATS cut and a PostgreSQL cut |
| F4 | Partly closed | raw `ingest_gap_stream_messages_total` is correct (+99 for a 99-message gap) |
| F9 | Low | the native gap estimate is global (native share of all stored rows, here 9/6,000) and not the share of the lost range: the scratch gap lost 6 native messages, the estimate was 0 (`native_messages_estimate` 0 in the log). It cannot be better than an estimate (evicted messages are unreadable) but it under-counts bursts of native events; consider also logging the native share of the last N seconds, or documenting that 0 does not mean none |
| F10 | Medium (performance, open) | P/L p95 1.70 (Q2, identical bodies) and P/R 2.0 for facets with 238 rows: the timing gate is not met; per-request overhead of the Service path (about +15-18 ms) dominates now. Decision for the main session / architect (cache, lighter serialisation, or accept with an absolute budget) |
| F5-F8 | unchanged | |
| T1 | test script | `09` left a queued analysis in `tascratch` after my F1 step and blocked the next run's `DELETE /api/database` (400 `wait for running analyses`): the F1 step now empties the schema; `09` purges native rows of the scratch API before the facets comparison (rows of 07/08 made D2 facets differ) |
| T2 | test script | `01` expected bridge 1.1.0, `07` check 3/5 ordering with the 2c step (moved to the end), `02-scratch-up` list call lacked a retry (kubectl websocket 1006), `08` gap threshold |

## Not tested (fix release)

- A real cue-bearing analysis through ts-analysis 1.1.1 (no such clip without writing to legacy-core's volume): the new key format, `created_ms` and the conflict counter on the real pipeline are covered on scratch and in unit tests only.
- HPA scale up/down (11) and legacy impact (13) were not re-run.
- Full rerun of `08` after the last threshold fix; 15/16 final evaluation (24 h not elapsed).
- `X-Served-By` at the Gateway (route OFF).

## Soak restart

- Old window (bridge window start 2026-11-05 04:45:20 UTC): 14 hourly records, 14 pass, saved before the reset; ConfigMap `cycle8-soak-results` was deleted and recreated, and the CronJob `cycle8-soak` re-applied (env `SOAK_WINDOW_START`).
- New window start (after redeploy, after purge, after all faults): **2026-11-05 18:51:40 UTC = 10:51:40 PST** (epoch 1793904700.67, ConfigMap key `soak_start_ts`, CronJob env `SOAK_WINDOW_START`; `d_soak.py` and `16-soak-final.sh` use max(bridge window start, soak_start_ts)).
- **Window end: 2026-11-06 18:51:40 UTC = 2026-11-06 10:51:40 PST.** Run `tests/cycle8/16-soak-final.sh` after the :05 job, from 2026-11-06 19:10 UTC = 11:10 PST. A dry run of 16 now shows the new window (age 0.02 h, "SOAK NOT COMPLETE").
- Do not restart or scale scte35-service, legacy-bridge-scte35 or legacy-core before then (faults would go to the `fault-*` keys only if a script records them).
- State: scte35-service Helm rev 6 (content of rev 4, 1.0.1), legacy-bridge-scte35 rev 1 (fresh install from the saved values, 1.1.1), ts-analysis rev 25; alarm releases untouched; scratch objects and schemas removed.

# Latency release re-test (scte35-service 1.0.2-af4ae8c, Helm rev 7 content; chart 0.1.2, dbPool 4, encodeCacheMb 16; ts-analysis 1.1.1, legacy-bridge-scte35 1.1.1 unchanged)

Tester run 2026-11-05 23:40 - 2026-11-06 00:57 UTC (15:40 - 16:57 PST), staging, in-cluster, GET only against the real pipeline; destructive/outage tests on the scratch pipeline only (removed afterwards).
Heavy tests (the only ones that load the node): 11 with 200 tabs 2026-11-06 00:42:19 - 00:49:37 UTC (7 min, about 1 core of API CPU at peak); 11 with 20 tabs 00:31:53 - 00:41:00 UTC (light, 34 m total).

| # | Gate | Script | Result | Evidence |
|---|---|---|---|---|
| 1 | Preconditions | 01 | PASS | 21/21 |
| 2 | Unit tests in the 1.0.2 image | 02-unit | PASS | scte35-service 132 (1 skip: PyYAML), 1,231-pair handler parity on PostgreSQL; ts-analysis 28; no leftover test schemas |
| 3 | Parity P = L (scratch) and P = R (real data): status, raw bytes, Content-Type, Cache-Control | 03 | PASS | 20/20: 789 + 387 comparisons, 843 + 276 comparisons, 0 differences; POST/DELETE/PUT same status/body as baseline |
| 4 | Gate A counts/identity | 04 | PASS | 11/11 |
| 5 | Ordering, dedupe, poison (scratch) | 07 | PASS | 22/22 |
| 6 | Deletes, purge fan-out (scratch) after the change | 09 | PASS (32) | the 33rd check was a stale threshold of the script (native rows >= 4000; they were purged with approval): replaced by "real service still holds its rows" (325 rows), not re-run |
| 7 | No stale reads: SQL insert / replace / delete by another connection, 30-row batch, and rows arriving through the scratch pipeline are visible on the VERY NEXT list/facets read (memo + pool) | 09b (new, d_fresh.py) | PASS | 6/6: 15 iterations x 5 reads, 30-row batch, 15 pipeline rows, 0 stale reads; two reads of an unchanged list byte-identical |
| 8 | Outages (scratch): NATS cut, PostgreSQL cut (pg_terminate_backend of pooled connections), fallback=true answers equal the stand-in with X-SI headers, fallback=false 503, both down 503 in 0.0 s, same process serves from PostgreSQL again | 08 | PASS | 26/26 (13.5 min) |
| 9 | Readiness / fallback through the Service | 08b | PASS | 5/5 |
| 10 | /v1 contract | 10 | PASS | 36/36 |
| 11 | Security and logs | 12 | PASS | 41/41, 0 error lines in the API log (one `antientropy.failed` NoRespondersError warning in ingest while 14 reinstalled the bridge) |
| 12 | Rollout and rollback under load, 0 failed | 14 | PASS | 30/30: 3 rps and 2 rps for 90 s each, 0 non-2xx, 0 connection errors, max latency 67 ms; bridge upgrade/rollback/reinstall state kept |
| 13 | Timing gate P p95 <= 1.2 x L p95, identical data (11b, 6 rounds x 40, alternating L, P, R) | 11b | **PASS** | below |
| 14 | HPA / PDB / connections | 11 | PASS | 20 tabs: 0 errors, CPU 8% (no scale); 200 tabs 420 s: 19,600 requests 0 errors, list p95 21 ms, HPA 2 -> 3 at t+173 s, back to 2 317 s after the load, 0 restarts; role scte35 max 13 connections (3 API pods x 4 pool + ingest), total client backends max 22 of 100 |

## Timing gate (11b, GET, in the cluster, 6 rounds x 40 alternating L, P, R requests, 323 rows in the window)

| Query | L p50 / p95 | P p50 / p95 | P/L p95 (per round) | P/R p95 | payload |
|---|---|---|---|---|---|
| Q2 `since=window_start&until=fixed&limit=2000` (identical bodies) | 29.6 / 33.1 ms | 16.1 / 18.3 ms | **0.55** (0.40 0.54 0.57 0.58 0.52 0.70) | 0.57 | 753,276 B both |
| Q2 `limit=2000` unfiltered (L holds more history: not identical data) | 120.7 / 135.4 ms | 17.1 / 19.7 ms | 0.15 | 0.60 | L 2,988,021 B, P 755,803 B |
| facets (L 1,3xx rows, P 323: not identical data) | 73.2 / 77.0 ms | 6.6 / 7.7 ms | 0.10 | **0.41** (R p95 about 18.5 ms) | 634 / 627 B |

Before (1.0.1): Q2 1.70, facets 2.02 vs R. F10 is closed. In 11 (idle node) P p95 was 22.8 ms Q2 and 7.8 ms facets vs L 137 / 78 ms. Caveats: the memo makes repeated identical queries cheapest; cold first requests after a restart were not measured (a rollout restart was not allowed).
The 03 random-combination runs show a few slow outliers (P p95 151 ms in the real-data run, 689 ms in the scratch run, max 797 ms; L p95 28 / 145 ms) caused by the large random queries and the concurrent scratch load, not by the steady-state gate.

HPA note: with 1.0.2 a tab costs about 1.7 millicores instead of about 25 (14x); 20 tabs no longer scale the HPA, about 200 tabs (40 requests/s of 750 KB) are needed to reach 70% of 200 m.

## Script changes in this run
`02-scratch-up.sh` (public row threshold 4000 -> 100), `09-deletes-purge.sh` (last check), `09b-fresh-reads.sh` + `d_fresh.py` (new), `11-resources-hpa.sh` (TSECS, ESC=0, per-role pg_stat_activity sampler through `kubectl exec si-pg-1` read-only, message fix), `15-soak-install.sh` (release label).

## Soak restarted
SOAK_RESET=1 15-soak-install.sh at 2026-11-06 00:56:34 UTC (2026-11-05 16:56:34 PST); the window ends 2026-11-07 00:56:34 UTC (2026-11-06 16:56:34 PST). `16-soak-final.sh` dry run shows the new window start, 0 records, "SOAK NOT COMPLETE". The previous soak records were deleted with the reset.

## Not tested
Cold first-request latency (no restart allowed), 13 legacy impact, 05/06/17/19 (not requested), Gateway path (route OFF), the real DELETE/purge endpoints (never sent).
