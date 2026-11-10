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

# Round 3 (tester/deployer, 2026-11-09 23:40 to 2026-11-10 01:00 UTC): fresh scratch, health-service 1.0.1-6cb7613, main release rev 2 unchanged

Scratch `si-c15-scratch` (with KV NODE_STATE_C15 / SOURCE_STATE_C15 and schema hs15scratch) was deleted with the user's approval and re-created with `scratch.sh`; main release, node-agent, ts-analysis, the 13 LiveSources untouched.

| Gate | Result | Note |
|---|---|---|
| G0 | 23 pass, 0 fail | run twice (fresh scratch; again immediately before G4): notifier enabled channels = 0 both times (`/api/notifications` settings.channels is `[]`) |
| G3 | 10 pass, 0 fail | load1 check REWRITTEN (see below); everything else unchanged and passing |
| G4 | 3 pass, 0 fail | `G4_APPROVED=yes`, notifier had 0 channels. Node RcvbufErrors delta 9997; ONE KERNEL_UDP_DROPS from health-service on `si.v1.health.shadow.event` with count 9997 (equal to the delta); nothing from health-service on `si.v1.health.event`. legacy-core's sampler (via legacy-bridge-events) published its own KERNEL_UDP_DROPS (9997) on `si.v1.health.event`: expected, not delivered (0 channels) |
| G5 | 12 pass, 0 fail | on a FRESH schema (round 2's two failures were the second run on a used schema) |
| G6 | 6 pass, 0 fail | FULL 1 h, 718 samples main vs legacy-core: order equal, key sets equal, id/name/url/enabled/status equal in >= 99 %; scratch CR stubs: disabled / restarting / order. Ran while G4 and G10/G19 ran |
| G9 | 3 pass, but NOT a 24 h result | see "G9 / 10b / G17" |
| G10 | 4 pass, 0 fail | with the live notification-service image `1.0.3-5527ae3` as the scratch notifier only (scratch schema c15notify, own Lease/Secret, test mode redirect to a mock webhook in si-c15-scratch, no internet egress): shadow -> not notified; live -> HIGH_CPU notified exactly once; back to shadow -> nothing new; leader killed during a live burst -> 0 duplicates. First attempt failed because the cycle 10 mock manifest hard-codes namespace `si-c10-scratch` (kubectl refused, nothing was created in c10); fixed in the harness |
| G11 | 22 pass, 0 fail | see below. SIGTERM takeover 5 s and 2 s, kill -9 takeover 5 s, epoch increases, per-node HIGH_CPU and HIGH_CPU_OK exactly once across each failover, 0 duplicate/missing outbox ids, UDP burst reported once with count 500 |
| G19 | 3 pass, 0 fail | HOST_REBOOT text in America/New_York, then UTC after the scratch notifier switched, then last known zone with the notifier down (the Python tracebacks in its log are the expected connection-refused while the notifier is down) |
| 10b, G17 | NOT RUN | preconditions not met: the 24 h side-by-side comparison does not exist yet (below) |

## Harness changes (tests/cycle15)
- `03-g3-values.sh` load1: the old check compared the agent's sample (up to 5 s old) with legacy-core's value read at another instant, on a node whose load1 moves 0.3-5 points per 5 s (trace seen: 8.54, 13.70 x5, 13.01 x5, 12.21 x5, 11.71 x5, 11.09). It now runs a read-only 1 s trace of the node's own `/proc/loadavg` (22 s, one ssh) around the reads and requires (a) the agent's value, at its own `.value.at`, within 0.1 of the node's min/max over +/-5 s of that time, and (b) legacy-core's value within 0.1 of the node's min/max over the 12 s before its read. The tolerance is therefore 0.1 plus however much the node's own load moved in that window (not a fixed 0.1 against an instant). Result: agent 13.70 (node range 13.70), legacy 13.01 (in range): pass.
- G11 `jq: parse error`: root cause found. `listen_bg` captured the driver's stdout including the trailer line `-- listen: 0 passed, 0 failed`, so the capture file was `[ ... ]` followed by a non-JSON line; jq printed the first array's result and then the parse error, so the old "exactly once" counts were computed correctly but sloppily. `common.sh` `listen_bg` now drops `^-- ` lines. G11 is stricter: the capture must be one valid non-empty JSON array (a parse error is a FAIL, never an empty count that could pass), counts are per (node, code), HIGH_CPU_OK is also required exactly once, duplicates are checked in both the Nats-Msg-Id and the envelope id and a missing id counts as a defect, and the burst's message count must equal the injected 500.
- G9: the same trailer broke `json.load` (fixed the same way); a quoting bug in its final echo (`\"`) fixed.
- G10: mock webhook manifest rewritten to the scratch namespace by `sed` (the cycle 10 file is not edited).
- 10b: the bridge release lives in `streaminsight-ingest` (helm list), the script used `-n $STG`; changed to `$ING`. Not run.

## G9 / 10b / G17: why not run
- The health-service main release has published in shadow since 2026-11-09 15:54 UTC (rev 1, 1.0.0), and 1.0.1 (rev 2) since about 20:25 UTC. At 00:10 UTC the shadow had run 8 h 16 min on the feed, 3 h 45 min on 1.0.1. The 24 h window ends 2026-11-10 15:54 UTC at the earliest (11-11 about 20:25 UTC if the 24 h must be on 1.0.1).
- What the EVENTS stream holds over the last 48 h: on `si.v1.health.shadow.event` two events, NIC_DOWN `enp1s0f1` at 15:54:48 (health-service sees the host network namespace; legacy-core in its pod netns cannot, a known and accepted data difference, G2) and the KERNEL_UDP_DROPS of G4; on `si.v1.health.event` (legacy bridge) one event, the same G4 KERNEL_UDP_DROPS. The G9 run (`HOURS=8.2`) therefore compares 1 hour with 1 event per side and passes, but it proves almost nothing: the only common event was deliberately injected. A natural 24 h with some real events is not yet there. Note for the user: when the shadow goes live, the NIC_DOWN for `enp1s0f1` would notify once (the interface really is down) while the legacy sampler never reported it.
