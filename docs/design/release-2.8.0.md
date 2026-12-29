# Release 2.8.0: overview, alarm timeline, SRT loss cause, channel reports

Status: design, not implemented. Base: 2.7.1. Line numbers refer to 2.7.1. "Page" files are under `src/streamscope/static/`.

Rules kept from `product-implementation-plan.md`: nothing new in `config.json` `streams[]` or in the notification settings; new
routes in a feature module listed in `api_ext.MODULES`; database changes only add; rollback to 2.7.1 keeps working.

| # | Request | Result |
|---|---|---|
| 1 | Input type on the overview | A type label on every card, both views |
| 2 | Choose one alarm in the graph | Alarms are selectable in the panel, in the lanes and from the problem list |
| 3 | Panel content out of reach | A click freezes the panel; the panel always fits the visible screen and scrolls inside |
| 4 | CC errors: SRT loss or already in the data | A cause for each error, and an SRT/RIST track in the timeline |
| 5 | Disabled inputs take space | Filter is Active / Attention / Inactive, Active first |
| 6 | Report for chosen inputs | Exists in 2.7.1 but is hidden; made visible, plus a "Report" button per channel |

## 1. Input type on the overview

**Today.** `streamCard` (`app.js:724`) and `simpleCard` (`app.js:769`) show the name only. Expert view has an SRT/RIST chip
(`srtChip`, `app.js:666`) inside "Technical details"; UDP and RTP show nothing. `/api/status?lite=1` already sends `url` and
`link_mode`, also for disabled inputs. No API change.

**Design.** A small neutral label after the name in the card title, in both views and in the channel details heading.

| Address | Label | Tooltip |
|---|---|---|
| `srt://` | `SRT` | caller or listener; encrypted or not |
| `rist://` | `RIST` | caller or listener |
| `rtp://` | `RTP multicast` / `RTP` | |
| `udp://` | `UDP multicast` / `UDP` | |

Multicast is IPv4 224-239 or IPv6 `ff..`. Pure function `siSimple.inputType(url, link_mode) -> {label, title}` in `ui/simple.js`.
An unknown scheme shows the scheme in capitals. The label never contains the address (it may hold a passphrase).

## 2 and 3. Alarm timeline

### Today, and why the panel cannot be read

- **The panel follows the pointer.** `updateReadout` uses `cursor ?? S.pin ?? latest` (`timeline.js:1450`). Leaving the chart clears
  the cursor (`timeline.js:1649`), so without a pin the panel jumps to the newest values before the pointer reaches it.
- **A pin does not freeze it.** The cursor wins over the pin, so crossing the chart changes a pinned panel too.
- **Its lower part is below the screen.** `.tl-readout` is sticky with `max-height: 100vh - 16px` (`styles.css:5568`). Until the page
  is scrolled the panel starts well below the top of the screen, so its last part, scrollbar end included, is cut off.
- **The alarm list is plain text**, cut at 8 rows (`timeline.js:1500`). It has no viewer impact or first step. Those are only in
  "Problems in this time range" (`ui/episodes.js:88`), with no connection to the chart.

**Interpretation of item 2:** choose one alarm among those shown for a time, or in the lanes, and see that alarm alone: when, which
PID, viewer impact, first step, messages. Filtering by alarm type already exists above the chart and stays.

### Layout

```
 [Channels v] [Alarm types v] [PID v] [Reset]
 [5m 15m 1h 6h 24h 7d 30d Custom]  [- + < >]  [Live]           window text  [Back] [Table]
 +-----------------------------------------------------------------------------------------+
 | 14:03:22  TS 10.2 Mb/s | Lost TS 14 | SRT unrecovered 2 | 8 alarms      click to freeze  |  value bar
 +---------------------------------------------------------------+-------------------------+
 | ALARMS                                    |                   | 14:03:22   [Frozen x]   |  fixed head
 | P1 PACKET_LOSS        ==  [==]            |                   | [< alarm] [alarm >]     |
 | P1 CC_ERROR           ==   ==             |                   |-------------------------|
 | P2 PCR_...                 =              |                   | ALARMS AT THIS TIME (8) |
 | BITRATE  ~~~~~~~~~~~~~~~~~~|~~~~~~~~~~~~~~~                   | P1 Packets lost     101 |  scrolls
 | NETWORK & CLOCK  ______/\__|_______________                   | P1 Packets missing  102 |  inside
 | SRT LINK   . . | . . . . . |  .   [Packets v]                 | ... every alarm, no cut |
 | CAUSE          L           S                                  | VALUES (PIDs, network,  |
 | 13:50        13:55       14:00       14:05                    |  SRT link)              |
 +---------------------------------------------------------------+-----  more below  v  ---+
 PROBLEMS IN THIS TIME RANGE
 x Viewer impact  Packets lost  PID 101 ...                              [Show on timeline]
```

The panel after an alarm is chosen (it replaces the list; the values stay below it):

```
 | [< All 8 alarms]                     |
 | P1  Packets lost            PID 101  |
 | Channel A                            |
 | 14:03:10 to 14:03:31, 21 s, 3 reports|
 | VIEWERS   Blocks in the picture...   |
 | CAUSE     Already in the stream      |
 |           before the SRT link        |
 | FIRST STEP ...      TELL  network    |
 | MESSAGES  14:03:10 6 TS packets lost |
 | [Zoom to it] [Previous] [Next]       |
 | [What does this mean?]               |
```

### Behaviour

1. **Value bar** above the chart, fixed height, always on screen (sticky): time, TS total, chosen network metric, link loss, number of
   alarms. It always follows the pointer. This replaces `.tl-sticky`, which 2.7.1 shows only below 1100 px.
2. **Panel time** is `S.pin ?? cursor ?? held ?? latest`.
   - Pointing without a pin updates the panel, as today.
   - Leaving the chart **holds** the last time. It does not jump to the newest values. The head says "Held" with a "Latest" button.
   - A click **freezes** it (the existing pin, renamed "Frozen" on screen). Pointing elsewhere then changes only the crosshair and the
     value bar. Another click moves the pin; Esc or "x" releases it.
3. **Panel height** is measured: `innerHeight - max(8, panel top) - 8`, at least 240 px, updated on scroll, resize and layout change.
   The head stays, the rest scrolls (`overscroll-behavior: contain`), and "more below" shows while content is hidden. Width 270 px,
   330 px from 1400 px screen width. Below 1100 px the panel is under the chart at full height; the page scrolls.
4. **Choosing an alarm**: every row in the panel is a button; so is each lane label (nearest bar to the panel time). Clicking a bar in a lane
   freezes that time and selects that alarm. "Show on timeline" in the problem list zooms to the problem and selects it.
5. **A selected alarm** has an outline, other bars are dimmed, a light band marks its time span through all tracks, and its PID is
   highlighted in the bitrate chart (existing `highlight`). If its PID is hidden it is drawn while selected; the checkbox is unchanged.
   Selection is cleared by "All alarms", Esc, a change of input, or when the alarm leaves the loaded data.
   Esc order: selection, then pin, then cursor or hold.
6. **All alarms** at the time are listed. The plain name comes first and the code is the tooltip. Messages of the selected alarm come from
   the existing `/api/alarms/list` request for the window `start - 1 s` to `end + 1 s`, filtered by code and PID, at most 50.
7. Touch: a tap freezes and selects. Keyboard: rows are normal buttons; the existing keys stay.

The overview timeline uses the same component and gets the same behaviour.

### Contracts (page only)

- `TL.state.selected = {stream_id, code, pid, start, end} | null`; `TL.selectAlarm(span | null, {zoom: false})`.
- `TL.pure`: `panelTime(pin, cursor, held, latest)`, `alarmAt(spans, stream, code, t, slack)`, `sameAlarm(a, b)`,
  `panelHeight(viewport, top)`.
- `ui/episodes.js` calls `TL.selectAlarm` directly (guarded with `typeof TL`), with the row's `stream_id`, `code`, `pid`, `start`, `end`.
  Zoom is the span plus 25 % each side, at least 60 s. The selected span is the one with the same channel, code and PID that overlaps.
- Viewer text comes from `siStatus.entry(code)`, the source the problem list uses. No API change for items 2 and 3.

## 4. Are CC errors caused by the SRT link?

### What exists today

- SRT is received by the process `srt-live-transmit` (SRT 1.5.4), started at `monitor.py:801-815`. It writes the transport stream to a
  pipe and a JSON report of libsrt counters every 200 packets. If the tool is missing or `srt_receiver` is `ffmpeg`, FFmpeg
  receives and **there are no statistics** (`monitor.py:1327`).
- Every report has: received, unique, lost, dropped, retransmitted and belated packets, RTT, bandwidth estimate, rate, receive
  buffer in ms and the negotiated latency (`srtstats.py:13`, `:75-80`). `SrtStats.tick` makes 1 s differences.
- RIST uses `ristreceiver` (librist 0.2.11). `riststats.py:19` maps its counters to the **same names**, so all below covers RIST as well.
- `packetsDropped` is the number that matters: packets **not** delivered to us. `packetsLost` were missing at first and are
  normally repaired.
- Stored: one row **per minute** (`srt_metrics`, `store.py:188`; `srt_1m` on Kubernetes). CC and loss are stored **per second**
  (`metrics`; `samples_1s`). So today the two can be compared only to the minute.
- Shown: an SRT/RIST dialog with RTT and packet charts (`app.js:1144-1376`), reachable from "Technical details". It has no CC
  errors and is separate from the timeline. The alarm `SRT_DROPPED` / `RIST_LOST` exists (`monitor.py:1198`, `:1211`).

A read-only look at the running system supports the approach: over 24 h three SRT inputs had 0 unrecovered packets, yet two of them had CC
errors. Those errors were in the stream before the SRT link.

**Defect found.** After a reconnect, `Analyzer.reconnected` (`analyzer.py:503`) resets the CC state but not the RTP sequence number. An SRT
input carrying RTP then reports one false PACKET_LOSS of tens of thousands of packets for the outage. The function's own comment says the gap
must not be counted. Fix: also set `last_rtp_seq = None`.

### Rule

Pure function in the new module `link_loss.py`. An *error second* has a CC increase or `loss_ts_packets > 0`. CC totals are
cumulative; a lower value than before is a receiver restart. For an error second ending at `t`, evaluated in this order:

| Cause | Condition | Text on the page |
|---|---|---|
| `monitor` | `socket_drops > 0` in that second | This monitor dropped packets. The stream may be fine. |
| `interrupted` | SRT/RIST: a no-signal second, or a gap over 5 s between samples, in the 5 s before `t` | The stream had just come back after an interruption. |
| `link` | dropped > 0 in the link window | Lost on the SRT link: N packets were not recovered in time. |
| `mixed` | as `link`, but the lost TS packets exceed 2 x 7 x N | Loss on the SRT link, and more loss than it explains. |
| `source` | SRT/RIST: statistics present in the window and dropped = 0 | Already in the stream before the SRT link. The link delivered every packet. |
| `network` | plain RTP: the RTP loss counter rose in that second | Lost between the RTP sender and this monitor. |
| `source` | plain RTP: no RTP loss | Already in the stream when it was sent: RTP numbers have no gap. |
| `unknown` | anything else | The reason, see limits |

- **Link window**: `t - 2 s` to `t + 2 s`. A report comes every 200 packets, so at low bitrates a second may have none (stored as null).
  If `t + 2 s` is not reached or its values are null, the window extends to the next reported second, at most `t + 10 s`. Until then the cause is
  `unknown` with reason `waiting`.
- 7 is the number of TS packets in a usual SRT or RIST packet (1316 bytes). The factor 2 avoids false `mixed` results.
- RTP inside SRT/RIST with cause `source` and a rise of the RTP loss counter adds: "Lost before the SRT sender: the RTP numbers inside have
  gaps."
- **Data without 1 s link values** (before 2.8.0): use the minutes that touch the window. Dropped = 0 in all of them gives `source`.
  Dropped > 0 gives `unknown`, reason `minute_only`. No minute gives `unknown`, reason `no_statistics`. So history is useful at once.
- Neighbouring error seconds with the same cause and at most 10 s apart become one event.

### What it cannot tell

These go into the user guide, and briefly into the help text.

- `source` means *before the SRT sender's output*: encoder, multiplexer, the network into the SRT sender, or an earlier SRT hop. We
  cannot see which one.
- `link` is a match in time (about 2 s), not proof for each packet. Source damage in the same 2 s as an SRT drop can be hidden.
- Dropped also counts packets the SRT **sender** gave up on and packets that failed decryption (libsrt 1.5.4). A receiver that is too slow is
  probably counted there as well; the libsrt documentation does not say, so this is an assumption.
- CC numbers wrap at 16, so lost TS packets are a lower bound. Link loss that hit only null packets gives no CC error.
- FFmpeg receiver: no statistics, always `unknown`.
- **Plain UDP** has no packet numbers: always `unknown`, except `monitor`. Text: "Plain UDP cannot show where packets were lost. Check other
  channels on the same network."
- RTP: a large reordering looks like loss.

Source for the counters: libsrt 1.5.4 [statistics.md](https://github.com/Haivision/srt/blob/v1.5.4/docs/API/statistics.md) and
[core.cpp](https://github.com/Haivision/srt/blob/v1.5.4/srtcore/core.cpp) (same project, so a single source).

### Storage

Three nullable columns: `link_lost`, `link_dropped` (integer), `link_rtt_ms` (real).

- Docker: on `metrics`, added as `ses_flags` was (`store.py:221`), written in `Store.metric`.
- Kubernetes: on `samples_1s`, new `SCHEMA_SQL_4` with `_add_column` (`reports.py:69`).
- One helper `link_loss.columns(point)` for both: null if there is no point, or it is not `connected`, or it is `stale`.
- The probe message **already carries** the 1 s point (`data.srt`, `probe_worker/store.py:112`). The metrics writer fills the columns from it: no
  message change, no probe-worker change, any upgrade order.
- `/api/metrics` keeps its present columns: `Store.rows` removes the three as it does `ses_flags` (`store.py:753`); PostgreSQL names its columns.
- `SERIES_FIELDS`, `samples_1m` and the reports are unchanged. Steps of 60 s and more read the existing minute table.
- Rollback: 2.7.1 names its columns when writing and ignores the new ones. After a Docker rollback `/api/metrics` shows them; harmless.
- Alternative rejected: a separate table for seconds with loss. It cannot tell "zero" from "not reported", which the rule needs.

### API

`GET /api/link-loss?channel=<id>&since=<s>&until=<s>[&step=<s>]`, module `link_loss.py` in `api_ext.MODULES`. On Kubernetes
metrics-service serves it (Exact match in its HTTPRoute, like `/api/channels/history`). It is not under `/api/streams`, which belongs to
probe-gateway.

```json
{"v": 1, "channel": "ch-a", "protocol": "srt", "since": 1000.0, "until": 1900.0,
 "t0": 1000, "step": 1, "resolution": "second",
 "columns": {"lost": [0, 3, null], "dropped": [0, 2, null], "rtt_ms": [22.1, 22.4, null],
             "buffer_ms": null, "latency_ms": null},
 "causes": {"available": true, "reason": "", "truncated": false,
   "totals": {"link": 1, "source": 4, "mixed": 0, "interrupted": 0, "network": 0, "monitor": 0, "unknown": 0},
   "events": [{"start": 1003.0, "end": 1004.0, "cause": "link", "reason": "", "seconds": 1, "cc": 3, "lost_ts": 14,
               "link_lost": 3, "link_dropped": 2, "rtt_max_ms": 22.4, "rtp_gap": false}]}}
```

- `protocol`: `srt`, `rist`, `rtp`, `udp` or `""`, from the channel address. On Kubernetes from source-registry; if it does not answer, `srt` is
  assumed when minute rows exist, else `""` with every cause `unknown`, reason `no_channel_info`.
- `resolution`: `second` for a step under 60 s with 1 s values; `minute` otherwise (then `buffer_ms` and `latency_ms` are filled and step is at
  least 60); `none` with null columns for UDP, RTP and the FFmpeg receiver. In each bucket: sum of lost and dropped, maximum RTT.
- `totals` count error seconds over the whole window. `events` are the newest 500, in time order; `truncated` tells if some were left out.
- `causes.available` is false with reason `range` for windows over 7 days. The columns still come. Kubernetes keeps 1 s rows for 8 days by default.
- `reason` of an event: `waiting`, `minute_only`, `no_statistics`, `plain_udp`, `no_channel_info` or `""`.
- 400 with `{"error"}` for a bad window (over 30 days, empty, not a number); 404 for an unknown channel.
- Reads: error seconds with a filter on `loss_ts_packets > 0` or the ERRORED / HEAVY_LOSS bits of `ses_flags`, then the rows around them.

### Page

- **New timeline track "SRT link" / "RIST link"** after "Network & clock", only for these inputs. A select offers *Packets* (default; unrecovered as
  red bars, repaired loss as an amber line), *RTT*, and *Buffer and latency* (minute values). The panel's values get a section with the same numbers.
- **Cause row** under the track; for RTP and UDP under "Network & clock", only when there are errors. One mark per event with a letter as well as a colour:
  `L` link, `S` source, `M` mixed, `I` interrupted, `N` network, `R` this monitor, `?` unknown. Pointing shows the text; a click freezes that time.
- **Selected alarm** of type CC_ERROR, PACKET_LOSS, SRT_DROPPED or RIST_LOST shows "Cause": events overlapping `start - 3 s` to `end + 3 s`. With several causes: "Mostly
  before the link (12 of 14 s)". `SRT_DROPPED` and `RIST_LOST` are always `link`.
- **SRT/RIST dialog**: one line at the top for its window, for example "Errors in this window: 0 s from the SRT link, 14 s already in the stream", and a
  "Show on timeline" button. The dialog's charts stay.
- Texts are in one place, `ui/link-loss.js`: `siLinkLoss.text(event, protocol)`, `.forAlarm(events, span)`, `.summary(causes, protocol)`.
- A 404 for the address (older metrics-service) hides the track and the cause for the rest of the visit. No error is shown.

## 5. Active and inactive inputs

**Today.** The filter is All / Attention / Disabled (`index.html:125-133`, `app.js:868-879`), and All includes disabled inputs.

**Design.** `Active` (default) / `Attention` / `Inactive`, each with its number. Inactive means the input is switched off (`status = disabled`). An
input that is on but has no signal stays under Active: it is a fault.

- If a search finds nothing under Active but does under Inactive: "No active channel matches. 2 inactive channels do." with a button to show them.
- With no active channel at all: "All channels are switched off." with the same button.
- After "Disable": "Channel A is off. It is now under Inactive."
- "Channels OK" counts active channels only (`app.js:845`): `9 / 9`, small text "4 inactive".
- The overview timeline select lists inactive channels last under a heading "Inactive"; their history stays available.
- The choice is not stored: the page always opens on Active. The wall already leaves disabled channels out (`ui/simple.js:223`).

## 6. Report for chosen inputs

**Today it exists but is hard to find.** The report editor has "Inputs: All inputs / Chosen inputs and sets" (`reports.js:322-331`). The list with checkboxes and a
filter appears only after choosing the second option. The server supports `scope.inputs` and `scope.sets` in both installs (`reporting/api.py:196`,
`report_service/service.py:193`). **No server change.**

**Defect found.** "Chosen inputs" with nothing ticked silently reports **all** inputs: an empty choice is treated as all (`compute.py:303`).

**Design.**

- The channel block moves directly under the report name as "Report for", with `All channels` and `Chosen channels`. The list is always visible; ticking a channel switches to
  "Chosen". Active channels first, then inactive, then removed. Above the list: filter, "Select shown", "Clear", and "3 chosen".
- "Chosen" with nothing ticked: Run, export, Save and Send are stopped with "Choose at least one channel". Saved reports are not changed.
- **"Report" button** on each Expert card and in the channel details (both views). It opens `#reports/channel/<id>` (id URL-encoded): a new unsaved report, last 24
  hours, that channel, named "<channel name> report", and runs it. Several channels: `#reports/channels/<id>,<id>` (each id encoded).
  The present `#reports/<run id>` link stays.
- The report heading names the channels when 1 to 5 are chosen, otherwise "12 channels" (from `meta.scope` and the inputs list, page only).
- Page text says "channels" as elsewhere; field names are unchanged.

## Work packages

No file is in two packages. Contracts are the ones above; each package tests against its own fixture of the JSON in section 4.

### Package A: link loss data

Files: `src/streamscope/link_loss.py` (new), `store.py`, `api_ext.py`, `analyzer.py`; `services/metrics-service/src/**` and its tests;
`deploy/metrics-service/templates/httproute.yaml`; `tests/r2_8/__init__.py`, `tests/r2_8/link/`.

Pinned digests or copies of `Store` and `Analyzer` in other services: only the test pin or the vendored copy is updated, after reviewing that service.

Tests:
- The rule: every row of the table, both edges of the window, null seconds with the extension, `waiting`, receiver restart, `minute_only`, merge at
  10 and 11 s, factor 2 for `mixed`, RIST.
- SQLite: new database, a 2.7.1 database opened by 2.8.0, then written by the 2.7.1 insert statement.
- PostgreSQL: migration twice, a probe message with and without `srt`, same answer as SQLite for the same rows.
- API: errors 400 and 404, 7 and 30 day windows, step 1 and 60, registry not available.
- RTP in SRT: a reconnect adds no RTP loss; a real gap still does.

### Package B: timeline and alarm panel

Files: `static/timeline.js`, `static/ui/episodes.js`, `static/ui/link-loss.js` (new), `static/ui/timeline.css` (new, loaded after `styles.css` and
overriding its `.tl-` rules), `tests/timeline/`, `tests/r2_8/timeline/`.

Tests (node): `panelTime` for all combinations, `alarmAt`, `panelHeight`, selection kept through a live refresh and cleared on an input change, all 12 of 12 alarms
listed, cause text for each cause and protocol, 404 fallback, markup escapes channel names and messages.

### Package C: overview, reports, page frame, guide

Files: `static/app.js`, `static/index.html`, `static/styles.css` (not the `.tl-` rules), `static/reports.js`, `static/reports-guide.html`,
`static/ui/simple.js`, `static/ui/help.js`, `docs/user-guide.md`, `tests/r2_8/page/`.

C adds the tags for B: `/ui/timeline.css` after `styles.css`, `/ui/link-loss.js` before `app.js`. The `/ui/` folder is already served in both installs. C's use of
`siLinkLoss` in the SRT dialog is guarded, so C works without B.

Tests: `inputType` table including IPv6 and an address with a passphrase (not shown), the three filters and their numbers, both empty texts, the report
scope with 0, 1 and 3 channels, both deep links with an id that needs encoding, no duplicate ids in the page.

### Order

A, B and C in parallel; merge A, then B, then C; then `./si test`. Release: metrics-service (its migration runs first), then the other services, web-ui last. The
version change is made once, after the merge.

## Acceptance checks

| # | Check | Pass |
|---|---|---|
| 1 | Overview with SRT, RIST, RTP and UDP inputs, Simple and Expert | The right label on each card; no address or passphrase in it |
| 2a | Click a bar in a lane; click a row in the panel; "Show on timeline" in the problem list | The same alarm is selected each way; its times, PID, viewers and first step equal the problem list |
| 2b | 12 alarms at one time | 12 rows can be reached and chosen |
| 3a | 1440 x 800, page not scrolled, 8 alarms. Click the chart, move across the chart to the panel, scroll it | The time does not change; the last value row can be seen |
| 3b | The same without a click | On leaving the chart the panel keeps the last time |
| 3c | Same at 1024 x 768 and 390 x 844, and with keyboard only | Everything can be reached |
| 4a | Loop a file with missing TS packets through a clean local SRT link | Every CC event is `source`; unrecovered is 0 |
| 4b | Clean file through an SRT link with 5 % packet loss and 20 ms latency at 50 ms delay | Unrecovered above 0; at least 95 % of error seconds are `link` |
| 4c | 4b with 1000 ms latency | Loss above 0, unrecovered 0, no CC errors |
| 4d | Stop the SRT sender for 30 s | No PACKET_LOSS for the gap; errors at the restart are `interrupted` |
| 4e | 4a and 4b with RIST; 4a with plain UDP and RTP | RIST as SRT; UDP `unknown` with its text; RTP `source` |
| 4f | Compare the SRT track with `/api/streams/<id>/srt` for the same hour | Lost and dropped sums are equal within one minute at the edges |
| 4g | 24 h and 7 days of one channel with 1 s data | Answer within 1 s and 3 s |
| 5 | Two inputs off | Not under Active; under Inactive; Enable moves one back |
| 6a | "Report" on a card | A report of only that channel for the last 24 h, its name in the heading; PDF and XLSX contain only it |
| 6b | Chosen channels, none ticked, Run | A message, no report |
| 7 | Upgrade 2.7.1 to 2.8.0 and back, Docker and Kubernetes | Data is recorded all the time; history from before is still shown |

4b needs packet loss on a private test link: use a small UDP relay that drops packets, not a change to the host's network settings.

## Not included

- Storing the cause with an alarm or using it in messages and reports. It is calculated on reading, so a better rule also applies to old data.
- A finer time resolution than 1 s, and per-packet matching. This needs a different SRT receiver.
- The page was analysed from its code; the running page could not be displayed in the design session. Check 3a confirms the cause and the fix on a real screen.
