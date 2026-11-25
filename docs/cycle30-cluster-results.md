# Cycle 30 cluster results (multi-stream capture)

Run 2026-11-25 on the lab k3s cluster against `http://streaminsight.example.org` (media-catalog 1.4.0, probe-worker 1.4.0, probe-gateway 1.4.0, web-ui 1.8.0). Production 192.0.2.159 was not touched. Scripts: `tests/cycle30/cluster/`.

## Gates

| Gate | Result | Evidence |
|---|---|---|
| G1 start skew, equal sizes | PASS | la + euronews (10 Mb/s multicast each), 60 s: both files 75000156 bytes, 398937 packets, whole 188-byte packets, sync OK, PCR span 59.97 / 59.99 s. `start_skew_ms` 0.2 / 0.1, `stop_late_ms` 0. Different feeds, so first-packet content cannot match; start stamps differ by 0.03 ms |
| G2 stop together | PASS | 3-member manual group, Stop all (`group_id`): `t_end` within 0.2 ms of each other, `stop_late_ms` 0, reasons `stopped manually`; second stop 400 `no recording is running in this group`; unknown id 404 `no running group gabcdef` |
| G3 trigger | PASS (alarm trigger; no manual fire exists) | watch=main (NEWS1-SRT-DIRECT-MAIN alarm UNREFERENCED_PID, followers la, sports1): all three fired at the same T, sizes = (pre 10 + post 15) x bitrate (62.5 / 31.25 / 62.5 MB), `pre_roll_s` 10, skew 13.6 / 0.0 / 0.1 ms. watch=any with two alarming leaders + la: one window, one file per member, no refire in 25 s. Disarm by `group_id` 200 |
| G4 failure policy | PARTIAL | pod kill NOT run (the cycle 16 parity collector is in its 24 h window, ends about 06:17 UTC 2026-11-26). Cascade logic exercised with a synthetic `.ended {early:true}` on the group's own core NATS subject: `stop_all` stops the other members 1.44 s later with `companion "B" stopped: disk too slow` (stored in origin.end_reason); `continue` keeps them recording (30 s). Source outage: not testable (production multicast sources cannot be paused). 20 s liveness path not run |
| G5 regression | PASS | `g5_regression.py` 16/16 apart from my wrong trigger body; `g5_trigger.py`: buffer 201, record 202 + stop 200, trigger arm 201/fire/disarm 200, error texts, download 200, delete 200. Single captures have no `group` in responses or status and `origin: {}` |
| G6 rollout/rollback | not run | not requested |
| G7 probe impact | PASS | 4 members (la 10, euronews 10, sports1 20, hbo 20 Mb/s) 600 s, clean rerun (first run was disturbed by a leaked headless browser polling thumbnails, discarded). socket_drops 0 -> 0, telemetry_drops 0, receiver_restarts 0, `receive_loop_age_s` max 0.002 s, receiver CPU +4..5 points, probe pod CPU +38..62 mCPU (< 100 mCPU), KV state max 10.1 KiB (limit 64 KiB), RSS +1 MB. Files: 750000244 / 750000244 / 1499999172 / 1499999172 bytes, skew 0.5-0.7 ms |
| G8 UI | PASS with 1 defect + 1 pre-existing | real browser (headless Brave over CDP; the built-in browser pane was not available to this agent), desktop 1280 and 375 px: add companion by keyboard (type, ArrowDown, Enter, Backspace removes chip, Escape closes picker only), summary line, button texts, Group captures strip with Stop all, card note and `Stop group (4)`, toast `Group saved: 2 files (56.6 MiB)` with Open both in Video Inspector, TS Analyzer group header + bar, report line, Inspector/PQ pickers with label and group, delete dialog (Cancel, Delete this file, Delete all). Defects D1 (NaN toast) and D3 (375 px overflow in TS Analyzer) below |
| G9 mixed versions | skipped | no old probes |
| Parity P2 error texts | PASS | `errors_p2.py` 15/15 |
| Free space / 2 GiB floor | read only | see D2 |

## Defects

- D1 (low, UI-visible): group trigger arm via the gateway returns `{"trigger": {...state}, "group": {...}}`; the monolith/design return the flat trigger state plus `group`. The UI toast prints `Trigger armed on 2 streams: -> NaN s before + NaN s after`. Cause: `services/probe-gateway/src/probe_gateway/groups.py` `arm()` line 226 (`_main(outs[0])` keeps the nested `trigger` key from probe-worker `group_arm`). Fix: `{**(self._main(outs[0]).get("trigger") or {}), "group": ...}`.
- D2 (medium, by design but weakens a limit): gateway groups.py line 152 `free_bytes=None`, so the fixed-duration size pre-check (`this group needs about N GB; M GB are free above the 2 GiB reserve`) is never enforced in the cluster; only the UI summary line blocks. Each member still refuses to start and stops below the 2 GiB floor (monitor.py 1552, 1669). Not exercised (a 24 h group of four inputs was refused by the permission system and would risk the disk). Fix: probes return `free_bytes` of the capture volume in `state` and the gateway passes it to `plan`.
- D3 (low, pre-existing since cycle 27): at 375 px the TS Analyzer view scrolls horizontally (page 432 px) because `.file-select { max-width: 420px }` (styles.css line 1347) is wider than the viewport; group labels lengthen the options. Fix: `max-width: 100%` inside the `@media (max-width: 600px)` block.
- D4 (doc): the design lists `mode: "manual"`; the API only knows `record` (without `duration_s` = until stopped) and `trigger`; any other value, including `manual`, silently becomes `buffer` (same as the monolith's `data.get("mode","buffer") == "record"`). Document it or reject unknown modes.
- D5 (info): `origin.group.clock_offset_ms` is stored as 0.0 while the start response reports the real estimate (13..43 ms) (known WP3/WP4 deviation). `cmd_latency_ms` includes that offset.
- D6 (info): right after arming, `/api/status` shows `trigger: null` for a member for up to about 1 s (state publish lag).

## Cleanup

All files with title `c30t*`, group ids g79c7bf g858699 g54abac g31aa9f g51864e g103434 ge81a68 gee9e24 gc79080 g266860 gefc336 g6dfa38, the single captures of G5 and the 5 s la file, and my analyses 1000002..1000006 were deleted. Pre-existing analyses 1000000 and 1000001 untouched. `/api/files` is empty, nothing armed or recording.
