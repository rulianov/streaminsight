# Implementation plan for the product suggestions (2.2.0 to 2.7.0)

Status: plan, 2026-12-25, against 2.1.0. Nothing is implemented. Input: [product-suggestions.md](product-suggestions.md) (IDs such as A1, B1 are
from there) and an availability review, whose needed rules are repeated in section 3.

Decisions used: Down also covers missing picture or sound and heavy loss, and the old calculation stays selectable; Simple view is the default;
content detection is an opt-in trial; read-only page first; general webhook.
Out of scope: SNMP, on-call products, HLS/DASH, sign-in and roles, AI assistant.

## 1. Releases

| Release | Content | Useful by itself because |
|---|---|---|
| **2.2.0** Understand | B3 defects, PTS clock fix, A1 status, D1 texts, B5 wording, D7 help, alarm episodes (B1), new availability rules | Wall, messages and reports answer "is it OK, what is wrong, whom do I tell" with one rule |
| **2.3.0** Set up and act | A2 test an input, A5 first start, mute and shared maintenance (part of B2), channel contacts, D5 evidence | Fewer mistakes and fewer useless messages |
| **2.4.0** See the content | C1 black, frozen, silent (trial), C2 expected content | Opted-in channels are checked for picture and sound |
| **2.5.0** Share | D2 Simple view (default), D3 read-only page, D4 customer report, B4 wall and phone | Managers and customers can use it |
| **2.6.0** Connect | A3 menu, A4 profiles, C4 webhook and Prometheus status, D6 quality wording | Other systems and larger installations |
| **2.7.0** Operate | Full incidents (B2), C3 ad marker supervision, C5 linked inputs | Teams can share the work |

**Changes to the proposed grouping**

- Phase 5 is split. Incidents need a new state store, and C5 feeds incident grouping. Webhook and menu need neither, so they should not wait.
- The alarm-episode part of B1 moves from phase 2 to 2.2.0: the new counters need it.
- The C1 CPU measurement (package 4A) can run at any time after 2.2.0 starts. It touches no product file.

**Rules for every release**

1. One coder agent per package, own branch and worktree, only the files listed. `services/<name>/` includes `deploy/<name>/`. A file has one owner per release.
2. Package "0" of a release merges first. It contains the shared contract and empty hooks; the others then run in parallel.
3. New HTTP routes go in the module of their feature. `api_ext.py` holds the list of these modules, and only its owner in a release edits it: that package
   first merges a small commit that registers empty modules for the others. Do not add routes to `ApiHandler.do_GET/do_POST/do_DELETE`: services pin those functions by digest. If a pinned
   function must change, review the service copy, then update the digest.
4. Database changes only add tables or nullable columns. No column changes meaning.
5. **New settings never go into `config.json` `streams[]` or into the notification settings document.** 2.1.0 builds `StreamConfig(**item)` at
   start, so an unknown key stops the Docker application after a rollback. An unknown destination type makes 2.1.0 switch all notifications off.
   Section 4.1 gives the place for new settings.
6. Merge gate: `./si test`, compared with an unchanged checkout. Deploy gate: cluster tests on the single node, one release at a time, then the
   Docker image on a test host.
7. Only synthetic channels are used for fault tests. Real inputs are read, never disturbed, except for the short receiver restart of a probe upgrade.

## 2. Finding: why PTS_ERROR dominates

**It is a defect in StreamInsight, not a stream fault.** Reproduced in the current code; the live evidence matches.

**Live evidence** (read-only, 7 days: 221,290 of 231,312 alarm records, 96 %)

- Two inputs produce almost all of them (from the 30-day totals), on some or all of their video and audio PIDs.
- Messages report up to 34 intervals "above 700 ms" on one PID in one second. At most one such interval fits in 0.7 s, so the count is impossible.
- The long episodes start within seconds to about a minute of packet loss or a reconnect, then run without a break for up to 16 days.
- The records stopped on the day of the 2.1.0 upgrade; why they stopped at that minute was not checked. The receivers now running had received the
  same inputs for about 15 hours without one PTS_ERROR.

**Cause** (`src/streamscope/analyzer.py`, `_pcr` and `analysis_time`)

- Between two PCRs, the analyzer estimates time as packets x `pcr_per_packet`.
- `pcr_per_packet` is updated when the new PCR step is within 50 % of the estimate. During loss, fewer packets arrive per PCR step, so the value
  can ratchet up, at most doubling each time.
- When loss ends the value is too high by more than the 50 % window, so every good PCR is rejected as an update. It never recovers.
- With a factor of about 20 or more, the clock runs ahead by over 0.7 s between PCRs, and normal PES packets look late.

In a simulation (20 Mb/s, PCR every 20 ms), seven PCR intervals with increasing loss raised the value 66 times. PTS_error then continued at
10 to 15 per second until the end of the test. Without loss: none.

**Fix (package 2A)**

1. Do not update `pcr_per_packet` from an interval in which CC, RTP or sync loss was seen.
2. Recovery: when three consecutive undamaged steps (above 0, at most 100 ms) agree with each other within 20 % but not with the stored value,
   adopt their mean.
3. On reconnect, clear `pcr_per_packet`, the last main PCR and `last_pts_at`.
4. Raise `analyzer_version` from 7 to 8, because offline file analysis uses the same clock.

The same wrong clock also feeds the live buffer and PTS/PCR time-base diagnostics, so those improve too.

**Limits of the finding:** the internal value is not exposed, so it was not read on the live system. Stored false records cannot be separated from
true ones with certainty; they are kept. PCR_REPETITION_ERROR (9,633 records) was not investigated.

## 3. Rules for 2.2.0

### 3.1 One classification per second

New pure module `src/streamscope/service_state.py`, used by the receiver (live) and by the report rollups (history).
Each 1-second sample gets `ses_flags`, a nullable integer. Null means "not measured", never "good".

| Bit | Name | Set when, in that second | Class |
|---|---|---|---|
| 1 | NO_SIGNAL | no TS packets (also idle samples while connecting, reconnecting or failed) | severe |
| 2 | SYNC_LOSS | the TS_sync_loss counter increased | severe |
| 4 | HEAVY_LOSS | (lost + TEI) / (received + lost) is 30 % or more | severe |
| 8 | NO_PAT | no valid PAT section arrived | severe |
| 16 | NO_PMT | no valid PMT section for any program | severe |
| 32 | NO_VIDEO | video is listed in a PMT and no video PID carried a packet | severe |
| 64 | NO_AUDIO | audio is listed in a PMT and no audio PID carried a packet | severe |
| 128 | PARTIAL | some, not all: one program, one video PID or one of several audio PIDs is missing | degraded |
| 256 | ERRORED | loss, CC, TEI or sync error below the severe limit | degraded |
| 512 | MONITOR | the monitor dropped packets itself (`socket_drops` > 0) | not charged |

- With MONITOR set, bits 4 and 256 are not set: the input is not blamed.
- With NO_SIGNAL set, bits 2 to 128 are not set.
- Use the last known PMT when the PMT itself disappears.
- In a multi-program stream, NO_VIDEO/NO_AUDIO mean that no program has it. A single lost program is PARTIAL.
- **Difference from the availability review:** it treats missing sound as degraded. The decision says Down, so all sound missing is severe.
- 30 % follows the G.826 convention. It is a constant in 2.2.0.

**State machine:** 10 consecutive severe seconds start Down, and those 10 count as down. 10 consecutive non-severe seconds end it, and those 10
count as up. Different severe causes add up. A gap of more than 5 s is unknown; it neither starts nor ends Down.

### 3.2 Channel status and its sentence

New pure module `src/streamscope/channel_status.py`: `derive(item, now, catalog) -> dict`. It is called by `MonitorManager.status()` and by
health-service, so both forms agree. Rules, first match wins:

| Status | Rule | Example sentence |
|---|---|---|
| **Not monitored** | Disabled; or state older than 10 s, unresponsive or restarting; or fewer than 10 samples since start and no severe second | "Monitoring is switched off." / "No current data from the monitor since 14:02." |
| **Down** | State machine says Down | "No sound for 52 s (since 17:18:29)." |
| **Down**, recovering | Down, latest seconds good | "Sound is back for 6 s. It was missing for 52 s." |
| **Degraded** | A severe second in the last 10 s; or PARTIAL for 2 s or more; or 3 errored seconds in the last 60 s | "1 of 3 sound tracks is missing since 17:18." |
| **OK** | Otherwise | "Picture and sound are arriving." |

- Failed, connecting and reconnecting inputs are not "Not monitored". The monitor works and nothing arrives, so they become Down after 10 s.
- Cause order for the sentence: NO_SIGNAL, SYNC_LOSS, NO_PAT, NO_PMT, NO_VIDEO, NO_AUDIO, HEAVY_LOSS, PARTIAL, ERRORED. Video and audio together
  read "No picture and no sound".
- Timing and table alarms (class `technical`) never change the status. The card shows "+3 technical".
- OK means correct delivery. Until 2.4.0 the help text says that black, frozen and silent content is not checked.

**Contract**, added to every item of `/api/status` and `/v1/status`:

```json
"channel": {"v": 1, "state": "ok|degraded|down|not_monitored", "since": 1798000000.0, "recovering": false,
  "cause": "NO_AUDIO", "causes": ["NO_AUDIO"], "code": "PID_ERROR", "sentence": "No sound for 52 s",
  "monitor_problem": "", "technical": 3, "basis": "flags|fallback"}
```

The receiver publishes its part as `service` in its state (KV `SOURCE_STATE` or the in-process snapshot):
`{"v":1,"state":"up|down","since":t,"flags":n,"severe_s":n,"good_s":n,"errored_60s":n,"partial_since":t|null,"samples":n}`.
Without `service` (an older probe-worker), `derive` uses `status`, `last_packet_at` and `active_alarms` and sets `basis: "fallback"`.
The page formats times itself from `since`; `sentence` is for messages and other clients.

**Messages:** the "Input down" detection uses `channel.state == down` with `basis: flags`, else today's rule. The setting `input_down_after_s`
still applies, counted from `since`, so the default is 15 s. Rule fields and stored codes `INPUT_DOWN`/`INPUT_RESTORED` stay.

### 3.3 Alarm explanation catalogue

- **Place:** one file, `src/streamscope/static/ui/alarm-catalog.json`. The page loads it; Python reads the same packaged file through
  `src/streamscope/alarm_catalog.py`. Services install `src/`, so there is no copy to maintain.
- **Entry:**

```json
{"v": 1, "reviewed": false, "alarms": {"PID_ERROR": {
  "name": "Picture or sound missing", "class": "viewer", "plain": "...", "viewers": "...", "cause": "Likely: ...",
  "first_step": "...", "tell": "encoder", "standard": "TR 101 290 1.6",
  "variants": {"video": {"name": "Picture missing"}, "audio": {"name": "Sound missing"}}}},
 "roles": {"encoder": "Encoder team"}, "words": {"PCR": "The clock inside the stream."}}
```

| Class | Codes | Default display |
|---|---|---|
| `viewer` | NO_SIGNAL, INPUT_FAILED, INPUT_RECONNECT, PACKET_LOSS, SRT_DROPPED, RIST_LOST, TS_SYNC_LOSS, PAT_ERROR, PMT_ERROR, CC_ERROR, PID_ERROR, TRANSPORT_ERROR | Shown |
| `technical` | MDI_DELAY_FACTOR, PCR_ACCURACY, PCR_REPETITION_ERROR, PCR_DISCONTINUITY_ERROR, PCR_JITTER, PTS_ERROR, CRC_ERROR, BITRATE, SDT_ERROR, UNREFERENCED_PID | Collapsed, always counted |
| `monitor` | RECEIVER_DROPS, RECEIVER_BACKLOG, RECEIVER_RESTART | Separate line: "problem of the monitor" |

- A test requires an entry for every code in `notify.ALARMS`. Text says "likely", never "certain".
- An unknown code shows its code and message, as today.
- `notify.ALARMS` keeps its priorities and codes. Labels stay as fallback.

### 3.4 Alarm noise and counting

- Stored records and their API do not change. The page counts **episodes**: events of one input, code and PID at most 25 s apart (`history.SPAN_GAP_S`).
  For the week measured, 231,312 records become 519 bars in the existing spans API.
- New `GET /api/alarms/episodes` (alias `/v1/alarms/episodes`), parameters as `/api/alarms/spans` plus `limit`:

```json
{"v": 1, "since": 0, "until": 0, "truncated": false, "totals": {"viewer": 4, "technical": 31, "monitor": 0, "records": 9012},
 "rows": [{"stream_id": "a", "code": "PTS_ERROR", "pid": 257, "priority": 2, "class": "technical", "start": 0, "end": null,
           "active": true, "duration_s": 518400, "records": 51840, "last_message": "..."}]}
```

- Exact 25 s gap, no joining. Beyond `limit` (default 500) `truncated` is true, and `totals` stay complete.
- An episode running at `since` is followed back at most 7 days: "constant for 6 days", or "7 days or more". From 24 h the page offers: accept
  (hide on this browser), change limit, open Details.
- The menu counter becomes "channels Down or Degraded now", taken from `/api/status`. It is right without opening the Alarms page.
- `p1_last_hour` stays in the API for older pages. Notification repeat rules do not change in 2.2.0.

### 3.5 Availability calculation and versioning

`options.availability_method`: `2` = new, `1` = calculation of 2.1.0. A saved report without the field uses 2. Every report, export and message
shows the method. Method 1 keeps today's code path, including its rounding, so old figures can be reproduced.

With M monitored, P maintenance, U unavailable outside maintenance, ES seconds with any error in available time:

| Figure (method 2) | Rule |
|---|---|
| Availability | (M - P - U) / (M - P) |
| Error-free time (replaces Health) | (M - P - U - ES) / (M - P - U) |
| Unknown time | Excluded, shown as coverage; "count as down" stays an option. Below 95 % coverage: "low confidence" |
| Outage edges | State computed with a margin around the period, then cut into days |
| Percentages | Truncated, never rounded up |
| Headline | Inputs meeting the target, then the worst, then the average (without a target mark) |

`merge_gap_s` applies to method 1 only. `outage_min_s` is the N of both entry and exit in method 2.

**Storage** (all additive)

| | Docker (SQLite) | Kubernetes (PostgreSQL, metrics-service schema 3) |
|---|---|---|
| Flag per second | `metrics.ses_flags INTEGER NULL` | `samples_1s.ses_flags int NULL` |
| Severe intervals, 400 days | `rpt_ses(stream_id, start, end, flags)` | `report_ses(source_key, start, "end", flags)` |
| Errored, not severe | `rpt_15m.err_only_s REAL NULL` | `report_15m.err_only_s float8 NULL` |
| Late data | not needed | `report_dirty(source_key, bucket)`: quarter hours to compute again |

The migration is unavoidable, because the cause of a bad second is not stored today. It is a nullable column without a table rewrite. 2.1.0 names its
columns when it writes, so it keeps working and leaves the new ones null.

**History**

- Signal and heavy loss are recalculated from raw samples: 30 days in Docker, 8 days on Kubernetes.
- Older periods use the stored no-signal intervals with the new 10-second exit rule.
- Missing PAT, PMT, picture and sound count from the upgrade on. `ses_exact_from` (in the meta table) gives the date shown in the report note.
- Backfill is resumable and newest first, like the existing one. Existing tables are never rewritten.

`GET /v1/reports/states` gains `ses: {source: [[start, end, flags]]}` and `coverage.ses_exact_from`. If metrics-service does not send them,
report-service uses signal loss only and adds a note.

## 4. Work packages

Notation: **P** = may run in parallel with the other packages of the release after package 0. Unit tests go to `tests/r2_2/<package>/` and so on, plus
the tests of the owned services. Each package lists its CHANGELOG lines in the hand-over; version and changelog files are edited at merge.

### 4.0 Release 2.2.0

| Pkg | Owns | Work |
|---|---|---|
| **20 Contract** (first) | new `service_state.py`, `channel_status.py`, `alarm_catalog.py`, `static/ui/alarm-catalog.json`; `pyproject.toml`; `services/web-ui/*`; `deploy/web-ui/*`; `index.html` (script tags only) | Both pure modules with full tests, catalogue with all texts. Folder `static/ui/` served as prefix `/ui/` (nginx location, one PathPrefix route, package data `static/ui/*`, recursive checksums in `prepare-context.sh`). Empty `ui/status.js`, `ui/help.js`, `ui/episodes.js`, loaded before `app.js` |
| **2A Receiver** P | `analyzer.py`, `monitor.py`, `receiver.py`, `store.py`, `services/probe-worker/`, `services/ts-analysis/`, `services/legacy-bridge/` (tests only) | PTS clock fix; flags per second; `service` in state; `ses_flags` in the sample row and in SQLite; `channel` in `status()` |
| **2B Cluster status** P | `services/health-service/` | `channel` in `/api/status`, `/v1/status`; `service` survives composition; stale and older-probe fallback |
| **2C Reports** P | `reporting/*` (all), `services/metrics-service/`, `services/report-service/`, `static/reports.js`, `static/reports-guide.html` | Section 3.5, vendored `report_state.py`, migration, backfill, page and all export formats |
| **2D Messages** P | `notify.py`, `services/notification-service/`, `static/notifications-guide.html` | Down rule, readable name and sentence first, code in small print, first step and role; vendored copy |
| **2E Alarms API** P | `history.py`, new `api_ext.py`, `app.py`, `services/alarm-service/` | Episodes endpoint in both forms. `api_ext.py` holds the new handler class in front of `GroupApiHandler`; `main()` uses it |
| **2F Page** P | `app.js`, `index.html`, `styles.css`, `ui/*.js`, `audio.py`, `services/media-batch/` (digest/tests only) | Card with status, sentence, viewers, first step; numbers under "Technical details"; Alarms table by episode; counters; "?" help and "How to read this page"; "channel" wording; silent-audio fix |

Notes for the coders:

- `ses_flags` is written by 2A and only read by 2C. 2C must treat a missing key and null alike. metrics-service 2.1.0 ignores the extra key.
- The generated copies (`tools/vendor_*.py`) are made by the package that owns the service.
- Audio fix: `_summarize` tests `last.get("true_peak") or 1e-6`, but the value is the text "0.000", which is true. Convert to a number first, then
  use the floor. A silent file must show "no sound", not a mathematics error.
- 2F can work against fixed JSON examples from package 20 until 2A, 2B and 2E merge.

**Merge order:** 20, then 2A, 2B, 2E, 2D, 2C, 2F.
**Deploy order:** metrics-service, alarm-service, scte35-service and other unchanged services, report-service, health-service, notification-service,
probe-worker, web-ui. Each step works with the 2.1.0 version of the others. A probe upgrade restarts each receiver once; expect a short gap per input.

**Unit acceptance**

- State machine: 9, 10 and 11 severe seconds; 9 and 10 good seconds; mixed causes; gaps; midnight; days of 23 and 25 h.
- Property: the down seconds of the days add up to the down seconds of the period.
- Generated TS with PAT, PMT, video, all audio and one of two audio removed for a known time, single- and multi-program.
- PTS: the loss ramp of section 2 gives no PTS_error more than 1 s after loss ends. A real 0.8 s PTS gap still gives exactly one.
- Method 1 equals 2.1.0 byte for byte in the figures, on saved fixtures.
- Docker and Kubernetes give the same method 2 figures from the same samples (extend `test_parity_monolith.py`).
- Catalogue complete; silent WAV and AAC files analysed; old probe state gives `basis: fallback`.

**Cluster acceptance** (synthetic channels)

| Test | Expected |
|---|---|
| Remove all audio for 60 s | Degraded at once, Down at 10 s (±2 s), message at about 15 s, OK 10 s after return. Report: 60 s (±3 s) down, cause "no sound" |
| Remove one of two sound tracks | Degraded, never Down; availability 100 % |
| Remove video; remove PMT; stop sending | Down with the right sentence each |
| 1 % loss for 5 min; 50 % loss for 30 s | Degraded; Down |
| 9 s without signal | No outage; error-free time falls |
| Stop one probe pod | Not monitored, not Down; coverage falls |
| Loss ramp, then clean for 10 min | No PTS_ERROR in the clean time |
| Alarm page with a fault of 10 min | One episode, 10 min; menu counter is right before the page is opened |
| 24 h with real inputs | Every difference between methods 1 and 2 explained; probe CPU within 5 % of 2.1.0; `/api/status` p95 not above 1.2 x |
| Docker image | The first six rows again; upgrade of a 2.1.0 data volume |

**Rollback:** previous image for each service, web-ui first, metrics-service last; no database step. Reports then use the old method. Flags are missing
for the time an old probe ran; reports treat that time as signal and loss only and say so. Docker: start 2.1.0 on the same volume.
Test both before release, including a second upgrade.

### 4.1 Release 2.3.0

**Shared contract (package 30, first).** Settings that 2.1.0 does not know live in a separate document per channel:

```json
{"v": 1, "contacts": {"encoder": "name or phone", "network": ""}, "profile": null, "content": null, "expected": null, "links": null}
```

- Docker: new SQLite table `channel_settings(stream_id, data, revision, updated)`.
- Kubernetes: annotation `streaminsight.io/settings` on the LiveSource, at most 16 KB. No CRD change. Write it with
  its own server-side-apply field manager: an older source-registry applies only its own fields, so an edit should keep the annotation. Package 30 proves this
  with a 2.2.0 registry first; if it fails, use a ConfigMap per channel.
- API: `GET/PUT /api/channel-settings/{id}` with `revision`; 409 on conflict. Contacts may be personal data: they are never logged and never appear on the
  read-only page.

| Pkg | Owns | Work |
|---|---|---|
| **30 Settings** (first) | new `channel_settings.py`, `api_ext.py`, `app.py`, `services/source-registry/`, `deploy/source-registry/` | Document, API, routes; empty handler modules for 3A, 3B, 3C registered in `api_ext.py` |
| **3A Test an input** P | new `input_test.py`, `services/probe-worker/`, `services/source-controller/`, `services/probe-gateway/`, their charts | `POST /api/inputs/test {url, interface, link settings}` returns 202 and an id; `GET /api/inputs/test/{id}` returns `{state, receiving, bitrate_bps, video, audio[], psi_profile, suggested, error}` |
| **3B Mute and maintenance** P | `notify.py`, `reporting/*`, `services/notification-service/`, `services/report-service/`, `services/health-service/`, `channel_status.py` | `POST/DELETE /api/mutes`; one maintenance calendar for messages, status and reports |
| **3C Evidence** P | new `evidence.py`, `services/media-batch/`, `services/media-catalog/`, their charts | `POST /api/evidence {stream_id}`: last 60 s, analysis, zip with summary, picture, timeline data, report and stream |
| **3D Page** P | `static/*` | Three-field form with Test, checklist, recommended rule, mute, calendar, evidence button, contacts |

- **3A on Kubernetes:** probe-gateway passes the request to source-controller, which starts one short pod with the normal pod builder, so interface and node
  selection match a real input. Listen 8 s, hard limit 45 s, at most 2 tests at a time, pod always removed. Passphrases go through a temporary Secret.
  Before saving a source with a receiver limit, the page says that the test uses one connection.
- **3B owners:** maintenance stays in the report store (its data and API do not move). notification-service and health-service read it every 30 s and
  keep the last copy. If it cannot be read at all, messages are sent. Mutes belong to notification-service (table `mutes`; Docker: `mutes.json`), last at most
  7 days and never change availability. During maintenance the channel keeps its real status with a "planned" label.
- **3C limits:** 20 packages or 10 GB, oldest removed first, pinned ones kept. Automatic saving when a channel goes Down is off by default,
  at most once per channel and hour.

**Acceptance:** test of a good, a wrong, a silent and an encrypted address; no pod or Secret left after success, timeout or controller restart. A muted
fault sends nothing and appears as muted; the end of the mute during a fault sends one message. Weekly window across a clock change. Evidence of an
audio loss opens offline and names the cause. A new installation finishes the checklist, with a test message to a local receiver.

**Rollback:** previous images. New tables, annotations and files are ignored; mutes stop working, so messages resume.

### 4.2 Release 2.4.0

| Pkg | Owns | Work |
|---|---|---|
| **4A CPU measurement** (first, any time) | `tests/r2_4/content-cost/`, results document | Replay captures of H.264, HEVC and MPEG-2, HD and UHD if available, with the command below, on the node, one channel at a time |
| **4B Detector** | new `content_check.py`, `monitor.py`, `receiver.py`, `services/probe-worker/`, `services/source-controller/` (pod size and restart rules), `packaging/docker/` | One low-priority FFmpeg per opted-in channel |
| **4C Expected content** P | new `expected_content.py`, `channel_settings.py`, `services/source-registry/` | Save and compare the expected state; accept in one click |
| **4D Status, texts, messages** P | `service_state.py`, `channel_status.py`, catalogue, `notify.py`, `services/health-service/`, `services/notification-service/` | Codes `BLACK_PICTURE`, `FROZEN_PICTURE`, `SILENT_AUDIO`, `CONTENT_CHANGED`, `CONTENT_CHECK_UNAVAILABLE` |
| **4E Page** P | `static/*` except the catalogue | Switch per channel, durations, schedule, cost, expected state |

- **Contract:** state gains `content: {v, state: "off|ok|fault|unavailable", black_since, frozen_since, silent_since, reason, cpu_percent}` and
  `service_info: {programs: [{number, video: [{pid, codec, width, height}], audio: [{pid, codec, language}], captions, scte35}]}`. Settings are in
  `channel_settings.content` and `.expected`. 4C exports `compare(expected, service_info) -> differences`; 4B calls it, so 4C merges first.
- **Method:** decode key frames only (`-skip_frame nokey`), scale to 320 px, `blackdetect`, `freezedetect`; decode the sound fully with `silencedetect`.
  One thread, `nice`, a bounded queue that drops data. The detector may never delay the receiver.
- A first synthetic test on a laptop (1080p25, 8 Mb/s, 40 s) used 0.3 s CPU with key frames and 3.9 s with all frames, and both found the same fault. This shows
  that the method works; it is **not** a figure for the node.
- `blackdetect` logs only when black ends. Read the start from frame metadata.
- **Default effect:** content faults make a channel Degraded and send a message. They do not count in availability during the trial, because a
  false alarm would change contract figures. Default 10 s for each check, off for every channel.
- Encrypted, multi-program or undecodable streams show "content not checked: reason", never OK for content.
- **Stop rule:** if 4A shows more than 0.25 CPU core for a normal HD channel, or the trial raises receiver lag or packet drops, 4B is not released and
  4C, 4D and 4E ship without it. Trial limit: 4 channels at first (installation setting).

**Acceptance:** black, frozen, silent and normal test channels, each fault found within 10 s + 5 s; normal channel 24 h without a content alarm; a
still picture with sound, and a quiet music channel with its schedule; killing or stopping FFmpeg changes nothing in the receiver; HD to SD and a lost
language are reported once and accepted in one click. 7-day trial with false alarms counted.

**Rollback:** previous images; the settings document is ignored. Switch the trial off first so that pod sizes return to normal.

### 4.3 Release 2.5.0

| Pkg | Owns | Work |
|---|---|---|
| **50 History API** (first) | `reporting/*`, `services/metrics-service/`, `services/report-service/`, `api_ext.py` | `GET /api/channels/history?hours=24`: per channel `[[start, end, state, cause]]`, from the severe intervals. Section "One-page summary" in reports (D4) |
| **5A Read-only service** P | new `share.py`, `services/share-service/`, `deploy/share-service/`, `packaging/docker/`, `deploy/si-release.sh`, `services/web-ui/share/` | Section below |
| **5B Simple view and wall** P | `static/*` | Simple/Expert switch, wall and phone views |

**Read-only page: security rules**

- A path on the existing address is not enough: a customer could remove the path and open the full application. It needs **its own port**.
  Kubernetes: a small service with its own Service object, not attached to the shared Gateway. Docker: a second port, handled by a separate server object.
- Off by default. A share has a name, chosen channels, an expiry and a random 256-bit token; only its hash is stored. Shares are managed from
  Admin, and can be revoked at once.
- GET only. An allow list of routes and an allow list of fields: name, status, sentence, history, pictures if allowed, published one-page reports.
  Never addresses, interfaces, contacts, node data, alarm message text or other channels. Unknown token and unknown channel give the same 404.
- Rate limit, `no-store`, strict content security policy, no referrer, tokens never in logs. The token travels in the link, so the page needs HTTPS outside a
  trusted network. The one package that creates shares runs in the main application, never on the shared port.
- An independent security review is a release gate. If it fails, 2.5.0 ships without 5A.

**Simple view:** default for a browser with no saved choice; Expert is one click and remembered. Same data and components. Links that open an expert page
still open it. The wall refreshes pictures of healthy channels every 30 s and faulty ones every 5 s.

**Acceptance:** scan every known application route on the shared port (404), field-by-field check of the answers, revoked and expired links, two shares that cannot see each other.
One-page report equals the technical report. Simple, Expert, wall and phone width checked in a browser with 1, 16 and 100 channels, light and dark, keyboard only.

**Rollback:** previous images; remove the share release or port first. Links stop working.

### 4.4 Release 2.6.0

| Pkg | Owns | Work |
|---|---|---|
| **6A Webhook** P | new `webhooks.py`, `notify.py`, `services/notification-service/`, `deploy/notification-service/` | Own document and table `webhooks` (rule 5 of section 1). JSON `v:1` with event id, channel, state, cause, sentence, since; HMAC-SHA256 signature; same id on retry |
| **6B Metrics** P | new `channel_metrics.py`, `api_ext.py`, `app.py`, `services/health-service/` | `GET /metrics/channels`, Prometheus text: state, since, bitrate, viewer episodes. No addresses |
| **6C Profiles** P | new `profiles.py`, `channel_settings.py`, `services/source-registry/`, `services/metrics-service/` | Four profiles; "Learn normal" proposes limits from stored samples, excludes Down time, and saves only after confirmation |
| **6D Page** P | `static/*` | Grouped menu with old links working, webhook and profile forms, quality verdict (D6) |

Webhook addresses: http and https only, no redirects, secret write-only. Private addresses are allowed, because the target is often internal; link-local
and loopback are refused. A verdict in 6D names the model and says "file comparison, not live".

**Acceptance:** receiver that is slow, failing or restarting gets each event at least once with one id; signature check; scrape with 100 channels under 1 s; profile preview equals the
saved values; every old `#` link opens the right page. **Rollback:** previous images; webhooks stop, other destinations continue.

### 4.5 Release 2.7.0

| Pkg | Owns | Work |
|---|---|---|
| **70 Contract** (first) | new `incidents.py` (pure grouping), `channel_settings.py`, `services/source-registry/` | Rules, links between channels, API schema |
| **7A Incident store** P | `services/alarm-service/`, `store.py`, `api_ext.py`, `app.py` | Tables `incidents`, `incident_channels`, `incident_notes`; open, update, close, own, note |
| **7B Ad markers** P | new `scte35_watch.py`, `services/scte35-service/` | No marker for N hours, no return, break too long; off by default |
| **7C Messages** P | `notify.py`, `webhooks.py`, `services/notification-service/` | One message per incident, updates and "cleared"; optional per rule, default off |
| **7D Page** P | `static/*` | Incidents page, linked channels, "main bad, backup good" |

- An incident opens when a channel goes Down, or is Degraded for 60 s. Channels that fail within 60 s and share an interface or sender join one incident; the page
  says "possibly related". It closes after 5 min of OK. One writer (the alarm-service lease holder) opens and closes.
- "I am on it" stores a typed name, shown as "entered name", because there is no login.
- C5 compares status only, not content.

**Acceptance:** eight channels lose one interface: one incident, not eight; a flapping channel stays one; restart of the writer creates no duplicate; notes survive an upgrade.
**Rollback:** previous images; incident tables are ignored and messages follow the old rules.

## 5. Parallel work

| Release | At the same time | Must wait |
|---|---|---|
| 2.2.0 | 2A, 2B, 2C, 2D, 2E, 2F (6 coders) | all for 20 |
| 2.3.0 | 3A, 3B, 3C, 3D | all for 30 |
| 2.4.0 | 4C, 4D, 4E; 4A at any time | 4B for 4A and 4C |
| 2.5.0 | 5A, 5B | both for 50 |
| 2.6.0 | 6A, 6B, 6C, 6D | – |
| 2.7.0 | 7A, 7B, 7C, 7D | all for 70 |

Coding of the next release may start when the current one is merged, but cluster tests run one release at a time. Next releases own the same page and
notification files, so do not run their page packages together.

## 6. Risks

| Risk | Answer |
|---|---|
| Availability figures fall after 2.2.0 | Method shown, old method selectable, change date noted, side-by-side check for 24 h |
| Wall, message and report disagree | One module for flags and state; one parity test over all three |
| Wrong advice in an alarm text | "Likely" wording; `reviewed: false` shows "draft text" in the help window until an engineer approves |
| Upgrade restarts receivers of real channels | Existing gradual probe rollout; announce it; no upgrade during a recording |
| Page file `app.js` is large and has one owner | New code goes into `static/ui/` modules |
| Decoding disturbs monitoring | Opt-in, 4 channels, measured first, stop rule |
| Read-only page leaks data | Own port, allow lists, review gate |

## 7. Deferred or not verifiable now

| Item | Reason |
|---|---|
| C6: live loudness, remaining TR 101 290 checks | Lowest priority. Loudness needs the C1 result; DVB checks need test streams with those tables |
| Loss limit as a setting (30 % fixed) | A change would mix two rules in the stored history. Add it when someone needs another value |
| Content faults in availability | Only after the trial shows the false-alarm rate |
| Built-in demo channel (A5) | A constant extra load on the shared node. The checklist does not depend on it |
| Removing false PTS records | True and false ones cannot be separated safely; they expire after 30 days |
| Accept a constant alarm for all users | Browser-only in 2.2.0; shared acceptance fits incidents in 2.7.0 |
| Real SRT/RIST tests with receiver limits, real ad markers, real Teams/Slack delivery | Need live sources or accounts; use local simulators and say so in the test report |
| CPU cost on the node, scale above the present inputs | Not measured yet; 4A gives the first figures |
| Usefulness for non-specialists | Needs a 30-minute session with two operators after 2.2.0 |

## 8. Needed from the owner

Nothing blocks the coding of 2.2.0. Later points, with the default if there is no answer:

| When | Question | Default |
|---|---|---|
| Before 2.2.0 is called final | An engineer approves the alarm texts | Ship marked "draft text" |
| Before publishing any release | A `v*` tag publishes public images; confirm each time | Build for the private registry only |
| Before the 2.4.0 trial | Which real channels, and may they be decoded all the time? | Synthetic channels only |
| Before 2.5.0 is switched on | Which port or address may be opened, to whom, and who provides HTTPS? | Feature installed but off |
