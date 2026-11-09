# Cycle 15 test results (deployer run, 2026-11-09, cluster, scratch + main in shadow; G4, G9, 10b, G17, G10, G19 NOT run)

Run: `HS_IMAGE=...health-service:1.0.0-378807b tests/cycle15/run-all.sh` (SKIP nothing; NT_IMAGE and RUN_G4 unset so G4, G10, G19 skipped by design; run-all killed before `99-cleanup.sh`, which deletes the namespace). Details of each defect: docs/cycle15-deploy-notes.md (D-1 .. D-8).

## In-image unit tests (Python 3.12.16, first real run)
- node-agent: 27 tests, 1 error (AppArmor denies `signal.raise_signal`), 2 skipped. Environment, not logic.
- health-service: 129 tests (with HS_TEST_DB_URL = the new `health` database, HS_TEST_ALLOW_REMOTE=1, per-test schemas dropped): 46 DB tests OK; 6 errors = tools/ not in the image (D-3); 2 skipped (other services' modules not importable). SQLite in the image 3.40.1 (D6 byte-exact path).

## Gates
| Gate | Result | Note |
|---|---|---|
| scratch install | PASS (after D-1 fix) | 2 ready, leader elected |
| G0 | 23 pass, 0 fail | KV settings, reservation, EVENTS subject, PG cap, notifier subject, shapes, RBAC, routes off |
| G1 | FAIL 1 | in-image unit run needs tools/ (D-3); baseline health.py check PASS |
| G2 | FAIL (many lines) | /api/health: `.events[]` keys only in health-service: the host-network view reports `NIC_DOWN enp1s0f1` (real, interface down on the node) that legacy-core (pod netns) cannot see. Data difference, not a shape bug. G2b history bytes: ran, no failure line |
| G3 | 8 pass, 1 fail | rate check is a harness timing artifact (6e-6 by hand) |
| G5 | 12 pass | all rules incl. NODE_STALE once |
| G6 | FAIL | 718 samples order equal, id/name/url/enabled/status equal; key sets differ: `rcvbuf_bytes` (D-6); CR stubs rejected (D-7) |
| G7 | 5 pass | /api/interfaces byte-identical |
| G8 | 15 pass, 1 fail | harness race (D-7) |
| G11 | 11 pass, 2 fail | SIGTERM takeover 14 and 17 s (> 5 s), kill -9 16 s PASS, no re-fire, no duplicate outbox (D-4) |
| G12 | 6 pass | sample gap 6 s, no event, no new AppArmor denial |
| G13 | 4 pass | 1000 requests, peak 3 conns per pod, server 41 of 100 |
| G14 | 7 pass, 2 fail | PG blackhole (D-8); alarm-service down, notifier down, NATS down PASS |
| G15 | 4 pass, 1 fail | harness quoting bug, verified by hand (D-7) |
| G16 | 3 pass, 3 fail | 1 / 4 / 4 failed requests in 720 / 600 / 600 (D-5) |
| G18 | 7 pass | peaks: health-service 81m / 107Mi, node-agent 18m / 23Mi (limit < 20m), /api/status p95 4 ms; scale part vacuous (D-7) |
| G4, G9, 10b, G17, G10, G19 | not run | approval / NT_IMAGE needed |

Side effects: synthetic events on `si.v1.health.c15.shadow.event` (23) and one real `si.v1.health.shadow.event` (NIC_DOWN); nothing on `si.v1.health.event`; no notification, Telegram, Slack or webhook traffic.

# Round 2 (deployer, 2026-11-09): health-service 1.0.1-6cb7613, scratch rev 8 and main rev 2 (shadow, routes OFF)

G4, G9, 10b, G17, G10, G19 NOT run. In-image unit tests (G1): `tests.test_vendored tests.test_replay_parity tests.test_engine` OK (tools/ now in the image; the 6 D-3 errors are gone).

| Gate | Result | Note |
|---|---|---|
| G0 | 23 pass, 0 fail | regression |
| G1 | 2 pass, 0 fail | was FAIL 1 (D-3) |
| G2 | 1 pass, 0 fail | was FAIL (the NIC_DOWN data difference is classified INFO by the fixed harness) |
| G3 | 8 pass, 1 FAIL (run twice, same result) | rate check now passes. `load1 within 0.1 of legacy-core's` FAILS: the node load1 is 12-13 and moves 0.1-0.3 per 10 s; agent 12.41 / 12.90 / 12.60 vs legacy 12.70 / 12.99 / 12.55 vs node /proc/loadavg 12.70 / 12.99 / 12.55 across 3 spot checks (agent values are the agent's own sample, up to 5 s old). Harness fragility at a busy node (instantaneous compare, no timestamps), not a value defect; NOT demonstrated passing |
| G5 | 10 pass, 2 FAIL | `rmemlow` got an extra NODE_STALE_OK and the HIGH_CPU row count is 2, not 1. Cause (verified in the scratch DB): this was the SECOND G5 run on the same scratch schema. The first run's NODE_STALE for the real node name `tsanalyzer` is still open in the persisted state, the second run's first `tsanalyzer` sample closes it (`NODE_STALE` 2, `NODE_STALE_OK` 1 rows) and the HIGH_CPU rows of both runs are in the table. Round 1 (fresh scratch) passed 12/12. A clean re-run needs a reset of the scratch schema (needs approval); NOT demonstrated passing in round 2 |
| G6 | 6 pass, 0 fail | main 1.0.1 vs legacy, **15 minutes (180 samples), not the 1 h** (SECONDS_TOTAL=900): order equal, key sets equal (rcvbuf_bytes now present), id/name/url/enabled/status equal; scratch CR stubs: disabled / restarting / order PASS. A first 1 h run before the main upgrade failed the key sets as expected (main was still 1.0.0) |
| G7 | 5 pass | regression |
| G8 | 16 pass, 0 fail | was 15 + 1 fail |
| G11 | 13 pass, 0 fail | SIGTERM takeover **4 s, 4 s** (runs 1 and 3, was 14-17 s), kill -9 1 s; no re-fire, no duplicate outbox id. Caveat: `jq: parse error` lines appear in the harness around the event-capture checks (the "exactly once" checks still evaluate PASS); the capture files were not re-inspected |
| G12 | 6 pass | regression |
| G13 | 4 pass | 1000 requests, peak 4 per pod, server 44 of 100 |
| G14 | 9 pass, 0 fail (after the harness fix) | the first run in round 2 still failed 2 (blackhole vacuous, see deploy notes); with the chart NetworkPolicy set aside the PG outage gives 200 + `X-SI-Partial: health-db`, history [], /readyz 200, clean answers 503 `database unavailable`, recovery in the same process, 0 container restarts. Also verifies the `tcp_user_timeout` / reconnect path in the cluster |
| G15 | 5 pass, 0 fail | was 4 + 1 |
| G16 | 6 pass, 0 fail | **0 failed requests** in 720 (helm upgrade), 600 (rollout restart), 600 (helm rollback); was 1 / 4 / 4 |
| G18 | 8 pass, 0 fail | main health-service peak 81m / 106Mi over 60 samples (3 pods), node-agent 18m / 22Mi, /api/status p95 4 ms; scale part is real now: 2,000 LiveSource stubs created (CRD accepted), no pods created, scratch /api/status p95 57 ms with 2,000 sources (scratch pods peak 208m / 127Mi under the load) |
| D-6 | PASS | `rcvbuf_bytes` equal to legacy's on 13 of 13 streams |
