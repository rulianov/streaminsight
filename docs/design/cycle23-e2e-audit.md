# Cycle 23: end-to-end correctness and usability audit

Status: design only. No code was changed. Baseline: `main` at 54ce6cf (streamscope 0.15.0, web-ui 1.2.0, legacy-core 0.15.0).
Lab monolith inspected read-only on 2026-11-21 (GET and the built-in browser only, plus `date`/`timedatectl` over ssh).
No cluster deployment exists, so the containerised version was reviewed in code only.

Out of scope here (owned by other cycles; bugs found there are only pointed to):
- cycle 18: Admin page
- cycle 19: Health page, "telemetry is incomplete", disk usage
- cycle 20: PQ
- cycle 21: alignment, PQ frame viewer, Video Inspector
- cycle 22: live-stream health reports

## 1. What was run and looked at

| Activity | Result |
|---|---|
| Monolith unit suite: `PYTHONPATH=src python -m unittest discover -s tests -p 'test_*.py'`, Python 3.14 scratch venv with the pyproject deps plus pyyaml; a copy of the package was installed so `importlib.metadata` resolves | 457 tests, 3 skipped (helm/kind), 1 failure, 1 error, neither in product code: **T1** and **T2** in section 3 |
| `tests/ui-theme` (24 tests) | 2 failures, both stale version pins: **T3** |
| `tests/cycle17` (email, 130 tests) | OK |
| `node --check app.js` | OK |
| Synthetic TS scenarios through `TsAnalyzer` (scratch script `c23synth.py`: PAT/PMT/SDT, H.264, AAC, DVB subtitles, controlled PCR jumps) | Reproduced **A1**, **A2**, **A3** and **A4**. Script: `/private/tmp/claude-501/-Users-rulianov-AppDevelopment-Claude-streaminsight/ff8aa490-7f37-4225-818e-5102f3da1736/scratchpad/c23synth.py` |
| Lab UI walk: Overview, input Details, Graph / network table, Alarms, SCTE-35, TS Analyzer report #44 (Summary/PCR & timing/PIDs) | Compared with `/api/status`, `/api/alarms/*`, `/api/scte35*`, `/api/analysis/44` |
| Lab API, 24 h of alarms (6 996 rows) grouped by input × code | Evidence for **A1**, **A2** and **A6** |
| Endpoint timings (curl, GET) | **P-series** |
| Layout at 1440 and 1920 px in both themes, plus basic accessibility probes | **U-series** |
| Containerised parity (code review of `services/*` against `src/streamscope`) | **C-series** |

Health, PQ, Inspector and Notifications pages were opened only far enough to confirm they load. They belong to other cycles.

## 2. Prioritised findings

Severity:
- **High**: wrong information, or a false or missing P1/P2 alarm, is shown to operators now.
- **Med**: misleading or incomplete information.
- **Low**: polish.

Runtime:
- **mono**: `src/streamscope`.
- **svc**: `services/*`.
- **both**: the code is shared. probe-worker, ts-analysis and legacy-core run the same `analyzer.py`/`monitor.py`, pinned through `BASELINE` in each `prepare-context.sh`, and web-ui serves the same `app.js`.

Effort: S < 0.5 d, M ≈ 1–2 d, L > 2 d.

### 2.1 Algorithms (TR 101 290, timing, PSI, alarms)

| ID | Sev | Area | Evidence | User impact | Proposed fix | Runtime | Effort |
|---|---|---|---|---|---|---|---|
| **A1** | High | PTS_error on non-AV PIDs | `analyzer.py:582-588` runs the 700 ms PTS repetition check for every PES PID with a PTS, including kind `data`: DVB subtitles, teletext, private PES. Lab: `la` raised **6 711 PTS_ERROR alarms in 24 h**, all on PID 111 "DVB subtitles", one every ~11 s (the 10 s rate limit). Synthetic run: subtitles every 1 s → 8 PTS_error on PID 258. | Alarm list, timeline, badge and notification routing are flooded with a P2 that is not an error: subtitle PES are sent only when a subtitle exists. Real P2s on `la` are hidden. | Apply PTS_error and `PTS_REPETITION` only where `streams[pid]["kind"] in ("video","audio")`. Keep `max_pts_gap_s` for data PIDs as information only. | both | S |
| **A2** | High | PSI repetition after a PCR discontinuity | `_check_repetition` (`analyzer.py:435-448`) measures PAT/PMT/SDT age in PCR stream time (`stream_time`, `analyzer.py:390-394`). A legal PCR jump (discontinuity_indicator set, e.g. a playout loop or splice) moves stream time by the jump. Every table then looks older than its limit, which raises PAT_error + PMT_error (P1) + SDT_error. `_pes` (`analyzer.py:582-588`) has the same flaw and also raises PTS_error on every A/V PID. Lab: `sports1` raised **PAT_ERROR, PMT_ERROR and SDT_ERROR together every 30 min 00 s, 48 times in 24 h**, with no PCR_DISCONTINUITY_ERROR (so the indicator was set). Synthetic: PCR −60 s or +60 s with the indicator → PAT 1, PMT 1, SDT 1, PTS 2. | Two false P1 alarms every 30 min on a healthy input. This trains operators to ignore P1. | On a PCR discontinuity (flagged or not), re-base the PSI and PTS timers: keep a monotonic "analysis clock" that advances by the expected interval across a jump, or reset `table_seen` and `last_pts_at` to `now` on discontinuity. For live inputs, prefer the arrival clock (`self.arrival`) for repetition checks when available; that is TR 101 290's own reference. Use stream time only for file analysis. | both | M |
| **A3** | Med | PCR_discontinuity threshold | `analyzer.py:406` uses `interval > 1000` ms. `timing.py:15-18` documents 100 ms per TR 101 290 2.3b. Synthetic: PCR +500 ms without the indicator is counted as **PCR_repetition_error**, not PCR_discontinuity_error. A2 then adds false PAT/PMT errors. | Wrong error class: an operator looks for a mux timing gap instead of a clock jump. | Classify as a discontinuity when the step is negative or larger than 100 ms, and as a repetition error when 40/100 ms < step ≤ 100 ms (see A4). Move the thresholds into named constants shared with `timing.py`. | both | S |
| **A4** | Med (decision) | PCR_repetition limit | `analyzer.py:413-418` and the label at `analyzer.py:39`: the TR 101 290 error fires above **100 ms**. The 40 ms limit only adds a P3 timing note. TR 101 290 2.3a defines PCR_repetition_error at 40 ms; 100 ms is the ISO/IEC 13818-1 maximum. Synthetic: PCR every 60 ms → 0 TR errors. `timing.py:12` also says "TR 101 290 2.3a" for the 100 ms check. | The UI labels this "TR 101 290", but streams that a TR 101 290 probe would flag pass here. | Default to 40 ms (strict DVB), keep a per-input "PCR repetition limit" of 40 or 100 ms, and correct the wording in `TR101290`, `timing.py` and the UI. **Question Q1.** | both | S |
| **A5** | High | PID_error never raised live | `PID_error` and `Unreferenced_PID` are only computed in `TsAnalyzer.finish()` (`analyzer.py:623-630`), which only `analyze_file` calls (`analyzer.py:1806`). Live inputs never run it. `notify.py:48` nevertheless offers "PID missing" (P1) as a rule code. | An audio or video PID that stops in a live feed raises no alarm. The TS bitrate barely changes, so the input looks healthy. | Live check: for each PMT-referenced PID of kind video/audio, raise PID_ERROR (P1) once its last packet is older than a per-input limit (default 1 s for video/audio, configurable). Clear the condition when packets return (see A10). Unreferenced_PID: a live P3 after 2 s of packets on an unknown PID ≥ 0x20. | both | M |
| **A6** | High | Alarm codes do not match notification rules | Live TR 101 290 alarms are stored upper-cased: `monitor.py:1171` `code = item["code"].upper()` gives `CC_ERROR`, `PAT_ERROR`, … (as in lab data). The notification catalogue offered in the rule editor uses mixed case: `notify.py:44-60` (`CC_error`, `PAT_error`, …), the same in `services/notification-service/.../notify_vendored.py:57`. Rule matching is exact: `notify.py:1460` `code not in rule["codes"]`. Unit tests pass only because they send the mixed-case code (`tests/test_notifications.py:37,141`). | A rule built by ticking e.g. "Continuity errors" never fires. Emails fall back to the raw code as title (`notify.py:1448`). The lab uses a priority-only rule, so this is latent today. | Normalise everywhere to the stored upper-case form. Change the `ALARMS` keys to upper case. Migrate saved rules on load (`codes` upper-cased). Make matching case-insensitive as a safety net. Add a test that feeds a real `StreamWorker` alarm into the notifier. | both | S |
| **A7** | Med | PMT_error per program | `analyzer.py:498` stores one `table_seen["PMT"]` for all programs. | In an MPTS, a program whose PMT disappears is not detected while any other PMT still arrives. | Track `table_seen[("PMT", program_number)]` for every program in the PAT. Name the program in the alarm and set `pid=pmt_pid`. | both | S |
| **A8** | Low | PAT_error scope vs label | The label says "…or table_id/scrambling error" (`analyzer.py:33`), but only repetition is checked. | The label claims more than is checked. | Add the two checks: a table_id ≠ 0x00 on PID 0, and scrambling_control ≠ 0 on PID 0. Or shorten the label. | both | S |
| **A9** | Low | CC_error edge cases | `analyzer.py:362` accepts any number of consecutive duplicate CCs, and checks CC on packets with transport_error_indicator set. | Repeated duplicates are missed. A corrupted header can create a CC error on a random PID. | Allow one duplicate only. Skip the CC/PID logic when TEI = 1 (count Transport_error only). | both | S |
| **A10** | Med (design) | Alarm raise/clear | Alarms are point events with a 10 s per-(code, PID) rate limit (`monitor.py:1220-1233`). There is no active/cleared state and no hysteresis. A suppressed repeat is dropped entirely, so its `value` (e.g. lost packets) is lost too. `PACKET_LOSS` says "N TS packets lost in the last second", and the losses in the next 9 s are never recorded. `BITRATE` compares one 1-second sample with no hysteresis. | Operators cannot see what is **currently** wrong, only what happened. Alarm totals under-count loss. VBR inputs make BITRATE flap. | Phase 1 (S): when suppressing, accumulate `value` and the repeat count, and flush them in the next emitted alarm ("… (3 repeats, 812 packets in 10 s)"). Phase 2 (M, **Q2**): an in-memory per-input "active conditions" set with raise after N s and clear after M s clean. Expose it in `/api/status` as `active_alarms` and as a column in Overview and Details. | both | S / M |
| **A11** | Low | SDT absent | `analyzer.py:446` raises SDT_error only if an SDT was seen once. A feed that never carries an SDT never gets SDT_error. | Correct for ATSC/North-American feeds, wrong for DVB. | Per-input profile "DVB / ATSC" (default ATSC for the lab); in DVB, an absent SDT raises SDT_error. Goes with Q1. | both | S |
| **A12** | Low | SCTE-35 decode review | `psi.py:433-621` was checked field by field against ANSI/SCTE 35 (splice_insert incl. event_id_compliance_flag, time_signal, splice_schedule, break_duration, segmentation_descriptor incl. delivery restrictions, components, sub-segments 0x34/36/38/3A/44/46, DTMF, time_descriptor, pts_adjustment wrap, CRC over section_length). **No decode bugs found.** Gaps: MID UPID (0x0D) is not expanded into its nested UPIDs, and `scte35_summary` has no out/in for `time_signal` (it comes from the segmentation type). | The SCTE-35 table shows "—" in **Out** for every `time_signal` (16 362 of 21 178 lab events). | Derive out/in from the segmentation type id: 0x10/0x20/0x22/0x30/0x32/0x34/0x36/0x38/0x3A/0x40/0x44/0x46 = start (out), the odd ids = end (in). Expand MID. | both | S |
| **A13** | Low | MDI, PCR jitter and drift (`netstats.py`) | Checked. RFC 4445 DF uses a virtual buffer at the measured rate per 1 s window. PCR_OJ is peak-to-peak of the residual over a 30 s linear fit. PCR_AC is the residual of PCR vs packet index per 1 s. RFC 3550 jitter is correct. Issues: the drift sign is undocumented (positive = stream clock slow vs server). The Overview network chart draws the global default limit (`app.js:1077-1089`, `NET_LIMITS`) instead of the input's own `df_limit_ms`/`pcr_jitter_limit_ms`, which the table next to it does use (`app.js:803-807`). The drift limit line is drawn only at +30. | The chart and the table can disagree for the same input. | Use the per-input limits in the chart. Draw ±30 ppm. Add a sign note in the tooltip. | both | S |
| **A14** | Low | SRT/RIST statistics | `srtstats.py`/`riststats.py` were checked: the deltas from cumulative `-f` counters, connection resets via sid or a counter going down, 60 s/15 min windows and latency advice are all correct. One issue: `dropped_60s` sums rows that also include disconnected seconds. That is harmless (they are 0), but `loss_percent_60s` over a reconnect mixes two connections. | None material. | None. Note only. | both | — |

### 2.2 What the UI shows (Overview, Details, Alarms, SCTE-35, TS Analyzer)

| ID | Sev | Area | Evidence | User impact | Proposed fix | Runtime | Effort |
|---|---|---|---|---|---|---|---|
| **U1** | High | "Degraded" count | `isAttention` (`app.js:351-363`) counts `telemetry_drops > 0`. That is a **cumulative** per-receiver counter (`receiver.py:44-48,155`) that never decreases. The card's own attention flag (`app.js:291`) does not include it. Lab: **Degraded 13 / Attention 13** while all 16 inputs run with 0 lost packets/s. The 13 are exactly the inputs with `telemetry_drops` between 1 and 16. | The headline KPI is wrong all the time. The "Attention" filter lists healthy inputs, and their cards show no reason. | Split the categories. **Input degraded**: signal loss, failed/reconnecting/restarting, loss/s > 0, socket drops, an active P1 (once A10 is done). **Monitoring degraded**: recent telemetry drops (cycle 19's `telemetry_drops_recent`), telemetry_error, receiver lag. Show a reason line on each card ("monitoring: 3 telemetry events dropped in the last minute"). Use one shared predicate for card and counter. The root cause of the drops is cycle 19. | both (same `app.js`) | S |
| **U2** | High | UI silently stops refreshing | Observed once: `refreshPending` stayed `true` for more than 10 min. Overview showed "Updated 7:37:41 PM" at 7:48, and input Details showed **SIGNAL LOSS** for `la` from 600 s old cached data while `la` ran at 10 Mb/s. `refresh()` (`app.js:5282-5309`) awaits per-view loaders, and `api()` (`app.js:71-76`) has no timeout, so one fetch that never settles freezes every later refresh. Not reproduced in a second 45 s run. The trigger is unknown; thumbnail requests (16/s, server RPC timeout 70 s, `receiver.py:252`) can saturate the browser's 6 connections per host. | The UI looks live but is frozen, which can produce false "signal loss" or hide a real outage. | `api()` with an `AbortController` timeout (15 s; 60 s for analysis endpoints). In `refresh()`, use `try/finally` per loader and fire-and-forget the view loaders, so `/api/status` keeps flowing. Show a stale banner when the last good `/api/status` is older than 15 s. Re-fetch `/api/status` before opening Details. Cap concurrent thumbnail fetches at 4. | both | S |
| **U3** | Med | Cumulative counters without a time base | The cards' "CC errors" (`app.js:330`), Details "Continuity errors"/"Sync errors" (`app.js:542-543`) and the network table "RTP lost/reordered" (`app.js:821`) are counts since the receiver started. Their value resets on a receiver restart. They are shown in red forever. Lab: Hallmark "CC errors **991**", while 0 lost/s and SRT "unrecovered 0/min". | The operator cannot tell whether the errors are happening now. Restarts silently reset the history. | Show "CC errors 15 min" from stored metrics deltas (`metrics.cc_errors` differences, restart-safe: treat a negative delta as a reset). The since-start total goes in a tooltip with the receiver start time. Red only when the 15-min value is > 0. | both | M |
| **U4** | Med | Time zone is never shown | The UI formats times in the **browser** zone with no zone label (`fmtClock`, `app.js:113-117`). Capture file names (`monitor.py:1238,1287`) and email times (`notify.py:220,612-614`) use the **server** zone (lab: America/New_York; browser here: America/Los_Angeles). Example: capture `…-20261111-134702-…` is listed at "11/11/2026, 10:47:22 AM". CSV exports are UTC ISO. | Times disagree between UI, file names, emails and CSV, and nothing says which zone is which. | **Owned by cycle 18 (work stream B, `docs/design/cycle18-admin-page.md` §4):** per-browser display zone, header zone label when it differs from the browser, zoned datetime inputs. Cycle 18 defers a "Server" zone option because no API exposes the server IANA zone. Cycle 23 adds only what cycle 18 does not cover: (a) `server_time_zone` (IANA name) in `/api/health` so cycle 18 can offer "Server" later; (b) always label the zone in the alarm/SCTE-35 table headers and chart axes, not only in the clock; (c) name the CSV time columns `*_utc`; (d) add the UTC offset to capture file names (`…-20261111-134702-0500-…`). **Q3.** | both | S |
| **U5** | Med | SCTE-35 page load | `/api/scte35?limit=2000` returns **4.67 MB**, uncompressed, in 2.2–3.3 s by curl (12.2 s once under load). The page re-fetches it **every 5 s** (`app.js:5297` → `loadScte`). Each row carries `raw_hex` and the full descriptor tree, and the table only needs the summary. `scte35` has no `ts` index (`store.py:55-58`), and the query holds the global store lock. | The browser downloads about 56 MB a minute on the SCTE-35 tab, and the lock contention delays metric inserts for every input. | 1) Add `CREATE INDEX scte35_stream_ts ON scte35(stream_id, ts)` and `scte35(ts)`. 2) Add `fields=summary` (pid, command, ids, pts, preroll, duration, segmentation, crc, position), with the full JSON loaded on "Decode". 3) Refresh incrementally with `since=<newest ts>`, or every 30 s. 4) Gzip JSON responses over 32 KiB (`Accept-Encoding`). | both (svc: scte35-service PG query, same shape) | M |
| **U6** | Med | SCTE-35 facet counts mix bases | `store.py:574-601`: the stream and command counts cover the whole table, but the PID and segmentation counts cover only the **last 5 000** events. Lab: commands sum to 21 178, PIDs to 5 000. | The filter dropdowns show inconsistent counts. | Count all four over the same base (all rows, using JSON1 `json_extract` for pid), or label the PID and segmentation counts "last 5 000". | both | S |
| **U7** | Low | SCTE-35 post-filter truncation | `store.py:540-543`: the PID, out, immediate, segmentation and CRC filters scan only the newest 50 000 rows, with no signal when this truncates. | Older matches go missing silently once the table grows. | Return `X-SI-Truncated` / `truncated:true` and say so in the label. Better: store pid/out/immediate as columns at insert. | both | S |
| **U8** | Low | Alarms by input id, not name | `inputCell(id, label = id)` (`app.js:1279`) is used in the report and log (`app.js:1671,1701`), and the SCTE-35 Source column and filter (`app.js:2213`) also show ids. The UI shows `sports1`, `la`, `SPORTS2`, while cards show "SPORTS1", "La". | A harder mapping for operators. Deleted inputs (`hallmark-161`) are indistinguishable from live ones. | Use `state.streams` names, with the id in a tooltip. Mark unknown or deleted ids "(deleted)". | both | S |
| **U9** | Low | Empty network chart for SRT/RIST | Network & clock for an SRT input shows "0 points · 1 s buckets · limit 50 ms" over an empty chart. All rows say "n/a", and the cards show "—" for MDI DF, PCR jitter and IAT jitter. | It looks broken rather than not applicable. | For link inputs, explain "IP arrival metrics are not available for SRT/RIST (re-buffered by the receiver); see link statistics". Default the metric select to "Lost TS packets" for them. | both | S |
| **U10** | Low | Splice PTS unit | The SCTE-35 "Splice PTS" column is shown as raw seconds (`14702.970933`, `app.js:2160`). | The unit is ambiguous. | Header "Splice PTS (s)" and a tooltip with the 90 kHz value. | both | S |
| **U11** | Low | Analyzer PID map for advertised-but-absent PIDs | Fine ("advertised; no packets captured"). Because of A5 this never becomes a PID_error in live. | — | Covered by A5. | — | — |

### 2.3 Accessibility and layout

| ID | Sev | Evidence | Fix | Effort |
|---|---|---|---|---|
| **X1** | Med | The main nav buttons have no `role="tab"`, `aria-selected` or `aria-controls`. Views have no `role="tabpanel"` (probe: all 8 tabs `null:null`). | Add the ARIA tab pattern and arrow-key navigation. | S |
| **X2** | Low | 11 form controls have no accessible name: `graph-stream`, `graph-range`, `net-metric`, `analyze-file`, `src-file` ×2, `src-stream` ×2, `scrub`, `t_unit`, `t_cooldown`. | Add `aria-label` or `<label for>`. | S |
| **X3** | Low | 7 `<h1>` elements in one document (one per view). | One `<h1>` (app name or current view); views use `<h2>`. | S |
| **X4** | Low | Status is conveyed by colour only on card metric values (red text) and the SRT chip dot. | Add an icon or text ("!"), plus `aria-label` on the chip. | S |
| **X5** | Low | At 1440 px the SCTE-35 table is 1 563 px wide; the "Decode" column is off-screen inside the scroll box. Overview, Alarms and TS Analyzer fit at 1440 and 1920 (no element beyond the viewport). Dark and light both render correctly; contrast is already covered by the `tests/ui-theme` checks. | Move "Decode" to the first column, or make the row clickable. Wrap the segmentation column. | S |

### 2.4 Performance (lab timings, GET, 16 inputs)

| ID | Endpoint | Time / size | Note |
|---|---|---|---|
| P1 | `/api/scte35?limit=2000` | 2.2–12.2 s / 4.67 MB | U5 |
| P2 | `/api/streams/<id>/series` 7 d | 3.3 s / 401 kB | Acceptable. 1 s rows for 7 days are aggregated per request. Optional: serve windows over 24 h from `pid_metrics`-style 1-min rollups. |
| P3 | `/api/alarms/summary` 30 d | 1.8 s | The A1 flood inflates it (6.7 k rows/day from one input). It shrinks after A1. |
| P4 | `/api/alarms/list` 7 d, limit 10 000 | 1.3 s / 2.1 MB | OK. |
| P5 | `/api/status` | 0.1–0.4 s / 80 kB, every 5 s | OK. `pid_packets`, `pes_timing` and `error_pids` are not needed on Overview; a `?lite=1` variant would cut it by about 70 %. |

### 2.5 Containerised parity (code review; cluster empty)

The services subclass the unchanged `ApiHandler` from the pinned baseline, so JSON shapes, units, defaults and caps match by construction. Every fix in 2.1 and 2.2 therefore needs a **baseline bump**: `BASELINE` in `services/{probe-worker,ts-analysis,scte35-service,alarm-service,metrics-service,health-service,probe-gateway}/prepare-context.sh` (most still pin 1eab3b9), plus a rebuild of legacy-core and web-ui (HEAD). The vendored notifier needs the same A6 edit in `services/notification-service/src/notification_service/notify_vendored.py`.

Service-only findings:

| ID | Sev | Evidence | Impact | Fix | Effort |
|---|---|---|---|---|---|
| C1 | Med | `health-service/selection.py:33-35,106-108` serves a frozen legacy entry unchanged, and `selection.py:20` strips `polled_at`. The monolith recomputes `snapshot_age_s` and sets `unresponsive` after 5 s (`receiver.py:237-249`). | When legacy-bridge stops, every legacy input shows **signal loss** (`app.js:252-256`) instead of "monitoring unresponsive". | Mark frozen entries older than 5 s `unresponsive` with the monolith's message, and recompute `snapshot_age_s`. | S |
| C2 | Med (unverified) | Probe and bridge publish state every 2 s (`probe-worker/config.py:64`, `legacy-bridge/config.py:46`). The UI signal-loss threshold is 3 s (`app.js:255`). | Inputs may flicker to "signal loss". | Publish every 1 s, or have the UI use `snapshot_age_s` to widen the threshold (`age + 3 s`). | S |
| C3 | Low-Med | Values over 64 KiB are trimmed (`probe-worker/app.py:207-220`, `legacy-bridge/status.py:28,93-97`), and `truncated` is stripped (`selection.py:21`). | On a large MPTS, PIDs show "not in PSI" and the SCTE-35 packet column is blank. | Put `pid_names`/`pid_packets` under a separate KV key and merge them in health-service. | M |
| C4 | Low | The 1-min rollup is used for windows over 8 days (`metrics-service/store.py:413-450`); the bucket is not a multiple of 60, and the first bucket includes up to 59 s before `since`. | Slightly different graphs than the monolith for long windows. | Align buckets to 60 s and clip the first minute. | S |
| C5 | Low | alarm-service does not send `X-SI-Partial` during a PostgreSQL outage (`alarm-service/api.py:206-217`); scte35-service does (`api.py:215`). | Probe alarms silently vanish during the outage. | Add the header and show it in the UI (U2's banner). | S |
| C6 | Low | `/api/status` returns 503 before the CR cache loads (`health-service/api.py:345-347`). | An error toast right after a restart. | Return an empty list with `retention_days`, or keep it and let U2's banner explain it. | S |
| C7 | Low | `alarm-service/report.py:29-30` rounds milliseconds, and writes `12.0` where the UI CSV writes `12`. | The server CSV differs from the UI CSV. | Truncate as JS does, and format whole floats without ".0". | S |

### 2.6 Bugs seen in other cycles' areas (pointers only)

- **Cycle 19.** `TelemetryStore.emit` (`receiver.py:44-48`) drops **any** event kind when its 256-slot queue is full, including `alarm` and `scte35`, not only metrics. Lab inputs show 1–16 dropped events since start. Any drop can therefore lose an SCTE-35 event or an alarm with no trace. Suggestion for cycle 19:
  - never drop `alarm`/`scte35`: use a separate unbounded or blocking queue, or coalesce the `state` events first;
  - expose drops per kind.
  - Also check whether long store-lock holders (U5's SCTE-35 query, alarm summaries) delay `ProcessWorker._event` enough to back up the pipe. This audit could not prove the correlation.
- **Cycle 19.** U1 uses cycle 19's new `telemetry_drops_recent` / `telemetry_drops_last_at` (`docs/design/cycle19-health-telemetry-and-disk.md`) instead of the lifetime `telemetry_drops`, so Overview's "Degraded" and the Health alert follow the same rule. W4 therefore merges after cycle 19's API change.
- **Cycle 22.** Its own data survey confirms A1: 220 896 of 286 847 stored alarms are `PTS_ERROR`, mostly from `la`. Its health reports will count those until W1 lands.
- **Cycle 22.** Live-stream health reports should consume A1, A2, A5 and A10. Otherwise the reports inherit the false PTS/PAT/PMT alarms. Raise this when sequencing.

## 3. Test-suite hygiene

| ID | Evidence | Fix |
|---|---|---|
| T1 | `tests/cycle14/test_round3.py:217` expects `POD_Q=$((H + 6))`; the script says `H + 7` (intentional, per its comment). | Update the assertion. |
| T2 | `tests/cycle15/test_lib15.py:112` imports `health_service.maintenance`, which needs `psycopg`; it errors without it instead of skipping. | `skipUnless(importlib.util.find_spec("psycopg"))`. |
| T3 | `tests/ui-theme/test_ui_theme.py:147,293` pin web-ui `1.1.0`; the current version is 1.2.0. | Read the expected version from `services/web-ui/VERSION`. |
| T4 | README says `python -m unittest discover -s tests -v`. That fails with "Start directory is not importable" unless `-p 'test_*.py'` is used from the repo root with `PYTHONPATH=src`, and the package must be installed for `importlib.metadata` (`test_inputs` health tests). | Document the working command, or add `tests/__init__.py` and a fallback version lookup. |

## 4. UI usability improvements (summary list)

1. One meaning for "Degraded", with a visible reason per card (U1). Separate "monitoring problems" from "stream problems".
2. A "stale data" banner and resilient refresh (U2).
3. Errors **now** vs **since start**: 15-min windows on cards and Details (U3). Later, an "Active alarms" strip (A10 phase 2).
4. Time-zone labels on tables, CSV and capture names, plus a server zone exposed for cycle 18's zone picker (U4; the zone picker itself is cycle 18).
5. A fast SCTE-35 page: summary rows, incremental refresh, the Decode button visible (U5, X5). Out/In shown for `time_signal` (A12).
6. Input names instead of ids in Alarms and SCTE-35 (U8).
7. Clear "not applicable for SRT/RIST" empty states (U9).
8. Consistent facet counts and a truncation notice (U6, U7).
9. Accessibility: tab roles, labels, one h1, non-colour status cues (X1–X4).
10. Alarm messages: repeat counts and accumulated values while rate-limited (A10 phase 1).

## 5. Work streams (no overlap with cycles 18–22)

Each stream lists the files and functions it touches. Streams W1, W2 and W3 touch disjoint functions and can run in parallel. W4 and W5 touch `app.js` and must be sequenced (or split by function and merged by the main session).

| Stream | Content | Files / functions | Depends on |
|---|---|---|---|
| **W1: TR 101 290 correctness** | A1, A2, A3, A4, A7, A8, A9, A11 | `analyzer.py`: `TsAnalyzer.feed_packet`, `_pcr`, `_check_repetition`, `_section`, `_pes`; constants `TR101290`. `timing.py`: `CHECKS` wording. `monitor.py`: `StreamConfig` (new `pcr_repetition_limit_ms`, `psi_profile`), `validate_stream`. `app.js`: input dialog fields only (`openStreamDialog`). Tests: new `tests/cycle23/test_tr101290.py`, built on the synthetic generator. | Q1 |
| **W2: Live PID_error + alarm semantics** | A5, A6, A10 phase 1 (phase 2 if Q2 = yes) | `monitor.py`: `StreamWorker._check_alarms`, `_alarm`, `state()`. `analyzer.py`: new `TsAnalyzer.pid_presence(now)`. `notify.py`: `ALARMS`, rule load/normalise, `_alarm`. `services/notification-service/.../notify_vendored.py` (same edit). Tests: `tests/cycle23/test_live_alarms.py`, `tests/test_notifications.py` (real upper-case codes). | W1 (shared analyzer file: merge after W1) |
| **W3: Store and SCTE-35 API** | U5 (index, `fields=summary`, `since` incremental, gzip), U6, U7, A12 (out/in) | `store.py`: `__init__` schema (indexes), `scte35_list`, `scte35_facets`, `_scte_labels`. `app.py`: `/api/scte35` handler, `_json` (gzip). `psi.py`: `scte35_summary`. svc: `scte35-service` PG query and index migration. | — |
| **W4: Overview truthfulness** | U1, U2, U3, U9, A13 chart limits, P5 `?lite=1` | `app.js`: `api`, `refresh`, `isAttention`, `streamCard`, `renderStatus`, `openStreamDetails`, `renderNetTable`, `drawCharts` (network part), `refreshThumbnails`. `app.py`/`monitor.py`: `MonitorManager.streams` (lite) and a `cc_errors_15m` field computed from `store.metrics` deltas. svc: health-service `selection.py` (C1, C2). | cycle 19 (`telemetry_drops_recent`) |
| **W5: Presentation polish** | U4 remainder (b–d), U8, U10, X1–X5 | `app.js`: `inputCell`, `scteRow`, `loadScteFacets`, CSV exporters (`#sf-csv`, alarm CSV around l.2103) and table/axis header labels. Not `fmtClock`/`clockOptions`/`show()`: those belong to cycle 18. `index.html`: control labels and headings. X1 tab ARIA goes on the nav **after** cycle 18 lands its Admin tab change. `styles.css`: SCTE table column order and wrapping. `monitor.py`: capture name stamp (l.1238, 1287). `monitor.py` `MonitorManager.health`: `server_time_zone`. | After W4 (same file) and after cycle 18 merges (nav, `show()`, clock). |
| **W6: Parity and test hygiene** | C3–C7, T1–T4, baseline bumps after W1–W5 | `services/*/prepare-context.sh` (`BASELINE`), `probe-worker/app.py`, `legacy-bridge/status.py`, `health-service/selection.py`, `metrics-service/store.py`, `alarm-service/api.py`/`report.py`. Tests: `tests/cycle14/test_round3.py`, `tests/cycle15/test_lib15.py`, `tests/ui-theme/test_ui_theme.py`, README test command. | last |

Files deliberately **not** touched: the Health page code (`loadHealth`, `health.py`), PQ (`pq*.py`, `loadPq`), Inspector/alignment (`media*.py`, `alignment.py`, `Insp`), the Admin page, and live-stream health reports.

## 6. Test plan

**Offline unit tests (`tests/cycle23/`, stdlib only, Python ≥ 3.11):**

TR 101 290 (W1), built on the synthetic TS generator:
- subtitle, teletext and private PES at 1–10 s produce no PTS_error; A/V gaps over 700 ms still do;
- a PCR jump of ±60 s with the indicator produces no PAT/PMT/SDT/PTS error;
- a PCR jump of +500 ms without the indicator produces exactly one PCR_discontinuity_error;
- PCR every 60 ms produces a PCR_repetition_error at the 40 ms limit and none at the 100 ms limit;
- an MPTS with one PMT stopped produces PMT_error for that program only;
- a non-zero table_id on PID 0 produces PAT_error;
- a third identical CC produces CC_error; TEI packets produce no CC error.

Live alarms (W2):
- `StreamWorker` with a fake store: a video PID stops for 1.5 s → one PID_ERROR, cleared when it resumes;
- rate-limited repeats are aggregated into the next alarm;
- the notifier with a rule `codes=["CC_ERROR"]` routes a real worker alarm;
- a saved rule with `CC_error` is migrated.

Store (W3):
- `EXPLAIN QUERY PLAN` uses the new index;
- `fields=summary` returns the documented keys only, `since` returns only newer rows, the truncation flag is set when more than 50 000 candidates exist, and all facets use the same base;
- out/in for `time_signal` across all segmentation type ids.

**UI (offline, both themes):** extend `tests/cycle17/ui/run_local.py`, which serves `static/` with fake JSON, with fixtures for:
- 16 inputs where some have telemetry drops: Degraded counts only real problems, and the card reason text appears;
- a `/api/status` that hangs: the stale banner appears within 15 s and the refresh loop recovers;
- an SRT input: the network section shows the n/a explanation;
- alarm names instead of ids;
- the SCTE-35 summary rows with Out/In on `time_signal`.

Capture screenshots at 1440 and 1920 in light and dark, with an assertion that no element of the SCTE-35 view exceeds the viewport except inside `.table-wrap`. Run `tests/ui-theme` (contrast) and the ARIA probe: tabs have roles, no unlabeled controls, one h1.

**Containerised:** extend the cycle-10/11 parity scripts with:
- frozen legacy entry → `unresponsive`;
- `/api/scte35?fields=summary` byte-identical between legacy-core and scte35-service;
- notification-service rule matching with upper-case codes.

Bump each service `BASELINE` and rebuild with Kaniko, one cycle at a time per CLAUDE.md.

**Lab verification (after an approved deploy; read-only checks):**
- 24 h after rollout: `la` PTS_ERROR on PID 111 = 0;
- `sports1` PAT/PMT/SDT at the 30-min mark = 0;
- `/api/alarms/summary?minutes=1440` total drops from about 7 000 to under 100;
- Overview "Degraded" equals the inputs with loss/signal problems (0 today);
- a forced audio-PID stop on a test source (RIST TEST / SPORTS1-VVC sender, with approval) raises PID_ERROR within 2 s;
- the SCTE-35 tab transfers under 300 kB per refresh;
- the time-zone label is visible;
- with the browser in a different zone than the server, the server-zone clock option matches capture file names.

## 7. Open questions (each with a recommended default)

1. **Q1: PCR repetition limit and profile.** Should the TR 101 290 PCR_repetition_error fire at 40 ms (strict DVB) or stay at 100 ms (ISO), and should an absent SDT be an error? *Default: 40 ms with a per-input override; profile ATSC (absent SDT is not an error).*
2. **Q2: Active alarm state.** Add raise/clear with hold times and an "Active alarms" view (A10 phase 2), or keep event-only alarms with aggregated repeats? *Default: yes. Raise after 2 s and clear after 10 s clean, in-memory only; event history unchanged.*
3. **Q3: Capture file names.** Cycle 18 owns the display zone. Should capture file names carry the UTC offset (`…-134702-0500-…`), or switch to UTC (`…T184702Z…`)? *Default: keep server local time and add the offset, so existing names still sort and read the same.*
4. **Q4: Card error counters.** Replace "CC errors since start" on cards with "CC errors, last 15 min"? *Default: yes, with the since-start total in a tooltip.*
5. **Q5: Live PID_error limit.** What timeout should apply? *Default: 1 s for video and audio. Data, subtitle and SCTE-35 PIDs are excluded, because they are naturally sporadic.*
6. **Q6: Existing alarm flood.** Should the 24 h × N days of false `la` PTS_ERROR and `sports1` PAT/PMT/SDT rows be purged after the fix? *Default: no. Keep the history (as decided for SCTE-35 backfill) and note the fix date in the release notes.*

## 8. Not determined

- **Root cause of U2's frozen refresh.** It was observed once, and the hanging fetch was not identified because the network log had rotated.
- **That `sports1`'s 30-min event is a playout loop with discontinuity_indicator set.** This is inferred from the period, from no PCR_discontinuity alarm, and from the synthetic reproduction. No capture was taken (that would need a POST).
- **Whether store-lock contention contributes to telemetry drops** (cycle 19).
- **Pixel-level layout at 1440/1920.** It was checked through element geometry and a down-scaled 1920 capture only. Headless Edge screenshots hung on the auto-refreshing page.
- **Live cluster parity**: no deployment exists. C2's timing risk is unmeasured.
