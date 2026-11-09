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
